"""Night Replay: rerun the first half of a recorded night on the current code (#1359, PRD #1350).

A Developer names the date of a past night and learns whether the night's
first half (from the captured pages and the extraction results to the
Scouting Candidates and Candidate History) comes out the same on the code of
the current checkout.

Everything the replay reads comes from Git:

- a night is a state-update commit whose run summary carries the date and
  which changes the extraction worklist, the file capture writes at the start
  of every night (a commit that saves only the workflow log, or a later
  feedback update of the same date, is not a night); when one date has
  several (a second attempt, a restart), the last is replayed, the published
  result;
- the state is the run directory as of the first parent of that commit;
- the evidence (Source Captures, extraction artifacts, worklist, outcomes,
  pre-collected results, the seen ledgers of the passes and the workflow log
  that holds the capture ledger) is the night's own, laid over that state;
- the weekly configs are those of the night's commit.

They are written into a temporary directory outside the checkout, never by
``git checkout``. Finalization and the MVP Pipeline then run there, the way
the workflow's ``finalize`` and ``pipeline`` stages run them, with the
night's date as the effective date, on a private State Store: a SQLite
database in the temporary directory, or the JSON files there. Nothing in the
checkout, its index, its refs or the production State Store is written, no
lock is claimed and no notice is sent, so a replay can run beside a real
night. Every network connection and every child process is refused while
the two stages run, so no request and no model call can leave the machine.

The comparison covers only what the first half decides, book by book. The
committed files of a night are written again by later stages (descriptions,
ISBNs, editions, marks, scores), so only declared first-half fields are
compared, and a book a later stage removed is recognised by the record it
left. ``VOLATILE_FIELDS`` is the one declared list of fields the comparison
ignores on top of that.

A night whose evidence is not in Git, or that today's code cannot read (its
sources declare no language), is ``not replayable``, with its reason, and
never ``differs``; both are decided from the night's own data. When only
some sources' evidence is missing, those sources are named and left out of
the comparison on both sides, and the rest of the night is still compared
(#1360). A failure of the replay itself (an exception on the current code,
an attempt to reach outside) is an error, not a verdict, so a broken change
is never mistaken for missing evidence.

A range of nights runs in worker processes, one fresh process per night,
because a replay patches process-wide things (sockets, ``subprocess.Popen``,
environment variables). The output is in date order whatever the
parallelism.

The listing (``--list``) reads Git, with a bounded number of Git calls, and
the Run Tapes of the checkout, and says how completely each night can be
replayed: the first half from Git, and the whole night from the tape of its
published start (#1363).

A night whose published start has a complete Run Tape is replayed whole from
it (:mod:`autoscout.taped_replay`) unless ``--first-half`` asks for the first
half from Git; a question the tape has no answer for is a Tape Miss.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import io
import json
import multiprocessing
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import traceback
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures import as_completed
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from datetime import date
from enum import StrEnum
from pathlib import Path
from pathlib import PurePosixPath
from typing import Any

from autoscout.git_envelope import STATE_UPDATE_COMMIT_SUBJECT
from autoscout.repository_root import repository_root
from autoscout.tape_secrets import shown

EXIT_IDENTICAL = 0
EXIT_DIFFERS = 1
# A refusal to run (bad arguments, no Git repository, an empty range) or an error in some night.
EXIT_REFUSED = 2
EXIT_NOT_REPLAYABLE = 3
# Some night's whole-night replay asked a question its Run Tape has no answer for (#1363).
EXIT_TAPE_MISS = 4
# When the nights of a range end differently, the first of these codes present is returned.
EXIT_PRECEDENCE: tuple[int, ...] = (EXIT_REFUSED, EXIT_DIFFERS, EXIT_TAPE_MISS, EXIT_NOT_REPLAYABLE, EXIT_IDENTICAL)

DEFAULT_RUN_DIR = "runs/current-weekly-pilot-russian"
DEFAULT_CONFIG = "configs/current-weekly-pilot-live.json"
CONFIG_DIR = "configs"

# Fields the comparison ignores, by the name the report gives them (a
# candidate field such as ``title``, or ``history.<field>`` for Candidate
# History), each with the reason its value cannot be made repeatable. A field
# here hides every real change to it. Empty: replayed from Git on the code of
# its own day, the first half of every night of the real history came out
# identical (#1361), so a first-half ``differs`` is a later change of
# behaviour, never non-repeatable output.
VOLATILE_FIELDS: frozenset[str] = frozenset()

WORKLIST_FILE = "codex-extraction-worklist.json"
OUTCOMES_FILE = "codex-extraction-outcomes.json"
RUN_SUMMARY_FILE = "run-summary.json"
REPLAY_CONFIG_FILE = "codex-replay-config.json"

# Extraction outcomes that say the night itself ended without the source's
# artifact: its absence from Git is the night's own result, not a gap.
OUTCOMES_WITHOUT_ARTIFACT = frozenset({"rejected", "absent"})

# What the stages before finalization wrote in the night: taken from the
# night's commit and laid over the state of the commit before it.
EVIDENCE_PATTERNS: tuple[str, ...] = (
    "codex-capture-*.json",
    "*-codex-extraction.json",
    "codex-helper-metadata-*.json",
    WORKLIST_FILE,
    OUTCOMES_FILE,
    "precollected-*.json",
    "*-seen-items.json",
    "*-seen-guids.json",
    "source-runs.json",
    "workflow-log.json",
)

PRE_SUPPRESSION_FILE = "internal-pre-suppression-candidates.json"
CANDIDATES_FILE = "scouting-candidates.json"
SUPPRESSED_FILE = "suppressed-candidates.json"
HIDDEN_BY_RULE_FILE = "hidden-by-rule.json"
EXCLUSIONS_FILE = "internal-exclusions.json"

# The pipeline's own files the comparison reads, and the Candidate History export beside them.
COMPARED_FILES: tuple[str, ...] = (
    PRE_SUPPRESSION_FILE,
    CANDIDATES_FILE,
    SUPPRESSED_FILE,
    HIDDEN_BY_RULE_FILE,
    EXCLUSIONS_FILE,
)

# The fields of a current candidate the first half decides. Descriptions,
# ISBNs, editions, marks, scores and the priority label (which the Soft
# Preferences judge again after descriptions) are filled or changed later.
CANDIDATE_FIELDS: tuple[str, ...] = (
    "candidate_id",
    "title",
    "primary_authors",
    "source_evidence",
    "independent_signal_families",
    "independent_signal_count",
    "primary_signal",
)

# The fields of a Candidate History record the first half writes. The Hard
# Rule marks are left out: a hide after descriptions writes the same marks.
HISTORY_FIELDS: tuple[str, ...] = (
    "candidate_id",
    "title",
    "primary_authors",
    "first_seen_date",
    "last_seen_date",
    "last_material_change_date",
    "source_evidence",
    "earlier_source_names",
    "independent_signal_families",
    "independent_signal_count",
    "primary_signal_strength",
    "editor_status",
    "editor_note",
    "editor_decisions",
)
HISTORY_PREFIX = "history."

# The fields of a book that follow from the whole set of its evidence: the
# merge of its mentions, the title and authors chosen among them, its signals.
# They are not compared for a book that also has evidence of a left-out
# source, because the night had that evidence and the replay cannot.
DERIVED_FROM_EVIDENCE: tuple[str, ...] = (
    "candidates",
    "title",
    "primary_authors",
    "independent_signal_families",
    "independent_signal_count",
    "primary_signal",
    HISTORY_PREFIX + "title",
    HISTORY_PREFIX + "primary_authors",
    HISTORY_PREFIX + "last_material_change_date",
    # A source of the book that is missing from the night becomes an earlier source.
    HISTORY_PREFIX + "earlier_source_names",
    HISTORY_PREFIX + "independent_signal_families",
    HISTORY_PREFIX + "independent_signal_count",
    HISTORY_PREFIX + "primary_signal_strength",
)

# What identifies one piece of source evidence; its notes and metadata are rewritten later.
EVIDENCE_FIELDS: tuple[str, ...] = (
    "source_name",
    "source_family",
    "source_url",
    "evidence_url",
    "source_check_date",
    "signal_type",
    "signal_strength",
    "current_rank",
)

VISIBLE = "visible"
ROW_CAPPED = "dropped by the row cap"
EXCLUDED = "excluded"

_GIT_TIMEOUT_SECONDS = 600
_DRAIN_CHUNK_BYTES = 65536
_SHOWN_VALUE_LIMIT = 240
RANGE_SEPARATOR = ".."


class Verdict(StrEnum):
    """The outcome of one night's replay."""

    IDENTICAL = "identical"
    DIFFERS = "differs"
    NOT_REPLAYABLE = "not replayable"
    TAPE_MISS = "tape miss"


VERDICT_EXIT_CODES: dict[Verdict, int] = {
    Verdict.IDENTICAL: EXIT_IDENTICAL,
    Verdict.DIFFERS: EXIT_DIFFERS,
    Verdict.NOT_REPLAYABLE: EXIT_NOT_REPLAYABLE,
    Verdict.TAPE_MISS: EXIT_TAPE_MISS,
}


class ReplayRefused(Exception):
    """The replay cannot run (no Git repository, an empty range), or one night's replay failed."""


class OutsideCallRefused(Exception):
    """Raised inside a replay when the code tries to open a connection or start a process."""


@dataclass(frozen=True)
class NightCommit:
    """The state-update commit of one night and the commit its state started from."""

    run_date: str
    commit: str
    parent: str


@dataclass(frozen=True)
class HeldNight:
    """A night Git holds: the start that is replayed (the last) and how many starts the date has."""

    night: NightCommit
    starts: int = 1


@dataclass(frozen=True)
class Evidence:
    """How completely Git holds the evidence of a night's first half.

    A *reason* makes the whole night not replayable; *missing_sources* are
    the sources whose part of the night is not replayable.
    """

    reason: str = ""
    missing_sources: tuple[str, ...] = ()

    def describe(self) -> str:
        if self.reason:
            return f"{Verdict.NOT_REPLAYABLE.value}: {self.reason}"
        if self.missing_sources:
            return f"first half: partial ({Verdict.NOT_REPLAYABLE.value}: {', '.join(self.missing_sources)})"
        return "first half: complete"


@dataclass(frozen=True)
class ReplayTree:
    """A night laid out in a temporary directory as the run server had it before finalization."""

    root: Path
    run_dir: Path
    live_config: Path
    night_files: Path


@dataclass(frozen=True)
class FieldDifference:
    field: str
    night: Any
    replay: Any


@dataclass(frozen=True)
class BookDifference:
    identity_key: str
    title: str
    authors: tuple[str, ...]
    fields: tuple[FieldDifference, ...]


@dataclass(frozen=True)
class NightReplay:
    """One night's verdict. *night* is None when Git holds no night of *run_date*."""

    run_date: str
    night: NightCommit | None
    verdict: Verdict
    books_compared: int = 0
    differences: tuple[BookDifference, ...] = ()
    # The sources whose part of the night is not replayable; left out on both sides.
    left_out_sources: tuple[str, ...] = ()
    # Why the night is not replayable, or the question its Run Tape had no answer for.
    reason: str = ""
    starts: int = 1
    workdir: str = ""
    # The Run Tape the whole night was replayed from (#1363), and the compared artifacts that differ;
    # for such a night, ``books_compared`` counts the compared artifacts.
    tape: str = ""
    artifact_differences: tuple[str, ...] = ()

    @property
    def exit_code(self) -> int:
        return VERDICT_EXIT_CODES[self.verdict]


@dataclass(frozen=True)
class NightError:
    """A night whose replay failed: not a verdict and not an evidence gap."""

    run_date: str
    night: NightCommit | None
    reason: str
    starts: int = 1
    workdir: str = ""

    @property
    def exit_code(self) -> int:
        return EXIT_REFUSED


NightResult = NightReplay | NightError


@dataclass
class BookRecord:
    """What the first half decided about one book, as comparable values by field name."""

    title: str = ""
    authors: tuple[str, ...] = ()
    values: dict[str, Any] = field(default_factory=dict)
    # Other values of a field that a later stage explains (a book it hid or excluded was visible after the first half).
    also_accepted: dict[str, set[str]] = field(default_factory=dict)
    # Some of the book's evidence came from a left-out source; some came from another source.
    touched: bool = False
    evidenced: bool = False


# ── Git, read only ────────────────────────────────────────────────────────


def _git(repository: Path, *args: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", "-C", str(repository), *args],
            input=stdin,
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
            # Reading must not refresh the index of a checkout a real night may be using.
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReplayRefused(f"Git could not be run: {exc}") from exc


def _git_text(repository: Path, *args: str) -> str:
    completed = _git(repository, *args)
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise ReplayRefused(f"git {args[0]} failed: {detail}")
    return completed.stdout.decode("utf-8", "replace")


def _repository_top(repository: Path) -> Path:
    completed = _git(repository, "rev-parse", "--show-toplevel")
    if completed.returncode != 0:
        raise ReplayRefused(f"{repository} is not a Git repository")
    top = Path(completed.stdout.decode("utf-8").strip())
    if _git(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").returncode != 0:
        raise ReplayRefused(f"the Git repository {top} has no commit")
    return top


@dataclass(frozen=True)
class GitObject:
    kind: str
    oid: str
    content: bytes


def read_objects(repository: Path, names: Sequence[str]) -> list[GitObject | None]:
    """The objects *names* (``<commit>:<path>``) name, in one Git call; None for each one Git does not hold."""
    if not names:
        return []
    completed = _git(repository, "cat-file", "--batch", stdin="".join(f"{name}\n" for name in names).encode("utf-8"))
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise ReplayRefused(f"git cat-file failed: {detail}")
    output = completed.stdout
    position = 0
    objects: list[GitObject | None] = []
    for _name in names:
        end = output.index(b"\n", position)
        header = output[position:end].decode("utf-8", "replace")
        position = end + 1
        parts = header.split(" ")
        if len(parts) != 3 or not parts[2].isdigit():
            # "<name> missing" or "<name> ambiguous": Git holds no such object.
            objects.append(None)
            continue
        size = int(parts[2])
        objects.append(GitObject(parts[1], parts[0], output[position : position + size]))
        position += size + 1
    return objects


def _json(item: GitObject | None) -> Any:
    if item is None or item.kind != "blob":
        return None
    try:
        return json.loads(item.content)
    except ValueError:
        return None


def tree_names(item: GitObject | None) -> frozenset[str]:
    """The entry names of a raw tree object."""
    if item is None or item.kind != "tree":
        return frozenset()
    hash_length = len(item.oid) // 2
    raw = item.content
    names = set()
    position = 0
    while position < len(raw):
        space = raw.index(b" ", position)
        end = raw.index(b"\0", space)
        names.add(raw[space + 1 : end].decode("utf-8", "surrogateescape"))
        position = end + 1 + hash_length
    return frozenset(names)


def _tree_exists(repository: Path, treeish: str) -> bool:
    return _git(repository, "cat-file", "-e", treeish).returncode == 0


def state_update_commits(repository: Path, run_dir: str) -> list[tuple[str, str]]:
    """Every state-update commit reachable from HEAD that changes the worklist, newest first, with its first parent."""
    listing = _git_text(
        repository,
        "log",
        "--full-history",
        "--format=%H %P%x09%s",
        "HEAD",
        "--",
        f"{run_dir}/{WORKLIST_FILE}",
    )
    commits: list[tuple[str, str]] = []
    for line in listing.splitlines():
        hashes, _, subject = line.partition("\t")
        if subject != STATE_UPDATE_COMMIT_SUBJECT:
            continue
        parts = hashes.split()
        if len(parts) < 2:
            continue
        commits.append((parts[0], parts[1]))
    return commits


def _run_date_of(summary: Any) -> str:
    if not isinstance(summary, dict):
        return ""
    try:
        return date.fromisoformat(str(summary.get("run_date", ""))).isoformat()
    except ValueError:
        return ""


def held_nights(repository: Path, run_dir: str) -> list[HeldNight]:
    """Every night Git holds, oldest first: per date the last state-update commit, and how many it has.

    Two Git calls, whatever the length of the history: the log, then every
    commit's run summary in one batch.
    """
    commits = state_update_commits(repository, run_dir)
    summaries = read_objects(repository, [f"{commit}:{run_dir}/{RUN_SUMMARY_FILE}" for commit, _ in commits])
    starts: dict[str, list[NightCommit]] = {}
    for (commit, parent), summary in zip(commits, summaries, strict=True):
        run_date = _run_date_of(_json(summary))
        if run_date:
            # Newest first, so the first start of a date is its last one: the published result.
            starts.setdefault(run_date, []).append(NightCommit(run_date=run_date, commit=commit, parent=parent))
    return [HeldNight(night=dated[0], starts=len(dated)) for _, dated in sorted(starts.items())]


def _outcomes_by_source(outcomes: Any) -> dict[str, dict[str, Any]]:
    """The night's extraction outcomes by source name, read as finalization reads them."""
    if not isinstance(outcomes, dict) or not isinstance(outcomes.get("outcomes"), list):
        return {}
    return {
        str(record.get("source_name", "")): record
        for record in outcomes["outcomes"]
        if isinstance(record, dict) and record.get("source_name")
    }


def _artifact_name(item: dict[str, Any], names: frozenset[str]) -> str:
    """The extraction artifact a work item resolves to, as finalization resolves it, against the night's files."""
    from autoscout.source_collection import codex_extraction_slug

    expected = str(item.get("expected_extraction_file", "")).strip()
    if expected:
        return expected
    source_name = str(item.get("source_name", ""))
    hashless = codex_extraction_slug(source_name, "")
    if hashless in names:
        return hashless
    return codex_extraction_slug(source_name, str(item.get("source_url", "")))


def sources_without_language(work_items: Sequence[dict[str, Any]]) -> tuple[str, ...]:
    """The sources of the night's work items whose captured metadata declares no language.

    A night's worklist carries each source's metadata as the night's config
    had it, and finalization builds the replayed sources from it. Before #645
    (nights up to 2026-09-03) sources declared no language; the current code
    has no reading for that, so such a night is not replayable. The rule reads
    the night's own data and never asks the current code whether it accepts it,
    so a change that breaks the reading of a good night stays an error.
    """
    from autoscout.source_language import source_language

    undeclared = set()
    for item in work_items:
        metadata = item.get("source_metadata")
        if not source_language(metadata if isinstance(metadata, dict) else {}):
            undeclared.add(str(item.get("source_name", "")).strip() or str(item.get("capture_file", "")))
    return tuple(sorted(undeclared))


def assess_evidence(
    *, config: str, config_present: bool, worklist: Any, outcomes: Any, names: frozenset[str]
) -> Evidence:
    """How completely Git holds the night whose run directory has *names*, from cheap checks alone.

    The whole night is not replayable when finalization cannot run on what
    Git holds: no weekly config, no readable or an empty worklist, sources
    that declare no language, or extraction outcomes that stop finalization.
    A source is not replayable when its Source Capture, its extraction
    artifact or its pre-collected result is not in the night's tree, unless
    the night's own outcome says the night had no artifact either (refused or
    absent).
    """
    from autoscout.codex_workflow import FINALIZATION_BLOCKING_TERMINAL_CLASSES

    if not config_present:
        return Evidence(reason=f"the night's commit has no weekly config {config}")
    if not isinstance(worklist, dict):
        return Evidence(reason=f"the night's extraction worklist {WORKLIST_FILE} cannot be read")
    work_items = [item for item in worklist.get("work_items") or [] if isinstance(item, dict)]
    precollected = [item for item in worklist.get("precollected_sources") or [] if isinstance(item, dict)]
    if not work_items and not precollected and not worklist.get("not_due_sources"):
        return Evidence(reason="the night's extraction worklist is empty, so finalization cannot run")
    undeclared = sources_without_language(work_items)
    if undeclared:
        return Evidence(
            reason=f"sources of the night's worklist declare no language, which the current code requires "
            f"(#645): {', '.join(undeclared)}"
        )
    recorded = _outcomes_by_source(outcomes)
    blocked = sorted(
        name
        for name, outcome in recorded.items()
        if str(outcome.get("terminal_class", "")) in FINALIZATION_BLOCKING_TERMINAL_CLASSES
    )
    if blocked:
        return Evidence(
            reason=f"the night's extraction outcomes are unfinished for {', '.join(blocked)}, "
            "so finalization cannot run"
        )
    missing: set[str] = set()
    for item in work_items:
        name = str(item.get("source_name", "")).strip() or str(item.get("capture_file", ""))
        capture = str(item.get("capture_file", "")).strip()
        if capture and capture not in names:
            missing.add(name)
            continue
        night_had_none = str(recorded.get(name, {}).get("outcome", "")) in OUTCOMES_WITHOUT_ARTIFACT
        if _artifact_name(item, names) not in names and not night_had_none:
            missing.add(name)
    for item in precollected:
        recorded_file = str(item.get("recorded_mentions_file", "")).strip()
        if recorded_file and recorded_file not in names:
            missing.add(str(item.get("name", "")).strip() or recorded_file)
    return Evidence(missing_sources=tuple(sorted(missing)))


def survey_evidence(repository: Path, run_dir: str, config: str, nights: Sequence[NightCommit]) -> list[Evidence]:
    """The evidence of each night, from its tree, worklist, outcomes and config, in one Git call."""
    names = []
    for night in nights:
        names += [
            f"{night.commit}:{run_dir}",
            f"{night.commit}:{run_dir}/{WORKLIST_FILE}",
            f"{night.commit}:{run_dir}/{OUTCOMES_FILE}",
            f"{night.commit}:{config}",
        ]
    objects = read_objects(repository, names)
    assessed = []
    for index in range(len(nights)):
        tree, worklist, outcomes, live_config = objects[4 * index : 4 * index + 4]
        assessed.append(
            assess_evidence(
                config=config,
                config_present=live_config is not None and live_config.kind == "blob",
                worklist=_json(worklist),
                outcomes=_json(outcomes),
                names=tree_names(tree),
            )
        )
    return assessed


def _safe_relative(name: str) -> PurePosixPath | None:
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in {"", "..", "."} for part in path.parts) or not path.parts:
        return None
    return path


def _extract(repository: Path, treeish: str, routes: Sequence[tuple[Callable[[PurePosixPath], bool], Path]]) -> None:
    """Write the regular files of *treeish* that a route's test accepts under that route's directory."""
    process = subprocess.Popen(
        ["git", "-C", str(repository), "archive", "--format=tar", treeish],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    assert process.stdout is not None
    unreadable: tarfile.TarError | None = None
    try:
        with tarfile.open(fileobj=process.stdout, mode="r|") as archive:
            for member in archive:
                if not member.isfile():
                    continue
                relative = _safe_relative(member.name)
                if relative is None:
                    continue
                targets = [destination for accepts, destination in routes if accepts(relative)]
                if not targets:
                    continue
                handle = archive.extractfile(member)
                if handle is None:
                    continue
                content = handle.read()
                for destination in targets:
                    target = destination.joinpath(*relative.parts)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
        # The tar reader stops at the end-of-archive blocks, before the padding Git writes after them.
        # Closing the pipe while Git still writes kills it with SIGPIPE and fails a good archive.
        while process.stdout.read(_DRAIN_CHUNK_BYTES):
            pass
    except tarfile.TarError as exc:
        # A failed archive writes no tar at all; Git's own message below says why.
        unreadable = exc
    finally:
        process.stdout.close()
        stderr = process.stderr.read() if process.stderr is not None else b""
        if process.stderr is not None:
            process.stderr.close()
        returncode = process.wait()
    if returncode != 0:
        detail = stderr.decode("utf-8", "replace").strip() or f"exit status {returncode}"
        raise ReplayRefused(f"git archive of {treeish} failed: {detail}")
    if unreadable is not None:
        raise ReplayRefused(f"git archive of {treeish} could not be read: {unreadable}")


def is_evidence(relative: PurePosixPath) -> bool:
    """Whether a run-directory file is the night's evidence rather than state (a top-level file only)."""
    return len(relative.parts) == 1 and any(
        fnmatch.fnmatchcase(relative.name, pattern) for pattern in EVIDENCE_PATTERNS
    )


def _is_compared(relative: PurePosixPath) -> bool:
    from autoscout.state_store.layout import CANDIDATE_HISTORY_DIR
    from autoscout.state_store.layout import CANDIDATE_HISTORY_FILE

    if len(relative.parts) == 1:
        return relative.name in COMPARED_FILES or relative.name == CANDIDATE_HISTORY_FILE
    return relative.parts[0] == CANDIDATE_HISTORY_DIR


def materialize_from_git(repository: Path, run_dir: str, config: str, night: NightCommit, workdir: Path) -> ReplayTree:
    """Lay the night out under *workdir*: the state before it, its evidence, its configs and its committed files."""
    root = workdir / "checkout"
    replay_run_dir = root / run_dir
    night_files = workdir / "night"
    replay_run_dir.mkdir(parents=True)
    night_files.mkdir(parents=True)
    if _tree_exists(repository, f"{night.parent}:{run_dir}"):
        _extract(repository, f"{night.parent}:{run_dir}", [(lambda path: not is_evidence(path), replay_run_dir)])
    _extract(
        repository,
        f"{night.commit}:{run_dir}",
        [(is_evidence, replay_run_dir), (_is_compared, night_files)],
    )
    if _tree_exists(repository, f"{night.commit}:{CONFIG_DIR}"):
        _extract(repository, f"{night.commit}:{CONFIG_DIR}", [(lambda path: True, root / CONFIG_DIR)])
    live_config = root / config
    if not live_config.is_file():
        raise ReplayRefused(f"the night's commit has no weekly config {config}")
    return ReplayTree(root=root, run_dir=replay_run_dir, live_config=live_config, night_files=night_files)


# ── The private State Store and the refused outside world ─────────────────


@contextlib.contextmanager
def _private_state_location(workdir: Path) -> Iterator[Path]:
    """Point every default and configured database location at *workdir* while the replay runs."""
    from autoscout.state_store import STATE_DATABASE_ENV
    from autoscout.state_store.sqlite_location import DATABASE_DIR_ENV

    database = workdir / "state-database.sqlite3"
    saved = {name: os.environ.get(name) for name in (STATE_DATABASE_ENV, DATABASE_DIR_ENV)}
    os.environ[STATE_DATABASE_ENV] = str(database)
    os.environ[DATABASE_DIR_ENV] = str(workdir / "state-databases")
    try:
        yield database
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _open_private_store(tree: ReplayTree, database: Path) -> Any:
    """The replay's own State Store over the temporary run directory, never the production one."""
    from autoscout.state_store import SQLITE_BACKEND
    from autoscout.state_store import BackendSelection
    from autoscout.state_store import open_state_store
    from autoscout.state_store import rebuild_from_json
    from autoscout.state_store import resolve_state_backend
    from autoscout.state_store import select_state_backend

    try:
        config = json.loads(tree.live_config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = None
    selection = select_state_backend(config if isinstance(config, dict) else None)
    selection = resolve_state_backend(
        tree.run_dir, BackendSelection(selection.backend, selection.selected_by, database)
    )
    if selection.backend == SQLITE_BACKEND:
        # Git keeps the database's JSON export; the replay builds its own database from it.
        rebuild_from_json(tree.run_dir, selection=selection)
    return open_state_store(tree.run_dir, selection)


@dataclass
class OutsideCalls:
    """The connections and processes the code tried to open during a replay."""

    attempts: list[str] = field(default_factory=list)


@contextlib.contextmanager
def refuse_outside_calls() -> Iterator[OutsideCalls]:
    """Refuse every connection, name lookup and child process while the block runs, and record each attempt.

    The attempts are recorded as well as refused, because code that isolates a
    source's failure would otherwise swallow the refusal.
    """
    calls = OutsideCalls()

    def refuse(kind: str, detail: str) -> OutsideCallRefused:
        calls.attempts.append(f"{kind} ({detail})")
        return OutsideCallRefused(f"a night replay may not {kind} ({detail})")

    def refused_connect(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        raise refuse("open a connection", repr(address))

    def refused_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        raise refuse("open a connection", repr(address))

    def refused_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        raise refuse("look up a host name", repr(host))

    class RefusedPopen(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            self._child_created = False
            program = args[0] if isinstance(args, list | tuple) and args else args
            raise refuse("start a process", Path(str(program)).name)

    patches: list[tuple[Any, str, Any]] = [
        (socket.socket, "connect", refused_connect),
        (socket.socket, "connect_ex", refused_connect),
        (socket, "create_connection", refused_create_connection),
        (socket, "getaddrinfo", refused_getaddrinfo),
        (subprocess, "Popen", RefusedPopen),
    ]
    saved = [(owner, name, getattr(owner, name)) for owner, name, _ in patches]
    for owner, name, replacement in patches:
        setattr(owner, name, replacement)
    try:
        yield calls
    finally:
        for owner, name, original in saved:
            setattr(owner, name, original)


def replay_first_half(tree: ReplayTree, run_date: str, workdir: Path) -> tuple[Path, list[Any]]:
    """Run finalization and the MVP Pipeline over *tree*; the run directory and the Candidate History it left."""
    output = io.StringIO()
    with _private_state_location(workdir) as database:
        try:
            store = _open_private_store(tree, database)
        except Exception as exc:
            raise ReplayRefused(
                f"the replay's private State Store could not be opened: {type(exc).__name__}: {exc}\n"
                f"{traceback.format_exc()}"
            ) from exc
        try:
            return _run_stages(tree, run_date, store, output)
        finally:
            close = getattr(store, "close", None)
            if callable(close):
                close()


def _run_stages(tree: ReplayTree, run_date: str, store: Any, output: io.StringIO) -> tuple[Path, list[Any]]:
    """Finalization and the MVP Pipeline with every outside call refused; the Candidate History they left."""
    from autoscout.codex_workflow import finalize_codex_run
    from autoscout.pipeline import run_pipeline
    from autoscout.state_store import Collection

    returncode = 1
    failure = ""
    calls = OutsideCalls()
    try:
        with (
            refuse_outside_calls() as calls,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            returncode = finalize_codex_run(tree.run_dir, tree.live_config, effective_date=run_date)
            if returncode == 0:
                run_pipeline(
                    tree.run_dir / REPLAY_CONFIG_FILE,
                    tree.run_dir,
                    tree.run_dir,
                    effective_date=run_date,
                    state_store=store,
                )
    except OutsideCallRefused:
        pass
    except Exception as exc:
        failure = f"the replay stopped with {type(exc).__name__}: {exc}\n{traceback.format_exc()}"
    # An attempt to reach outside is named first: the exception may only be its consequence.
    if calls.attempts:
        raise ReplayRefused("the replay tried to reach outside the machine: " + "; ".join(calls.attempts))
    if failure:
        raise ReplayRefused(failure)
    if returncode != 0:
        raise ReplayRefused("finalization of the night's captures failed:\n" + output.getvalue().strip())
    history = store.read(Collection.CANDIDATE_HISTORY)
    return tree.run_dir, history if isinstance(history, list) else []


def committed_history(night_files: Path) -> list[Any]:
    """The Candidate History the night committed, read from its JSON export in either layout."""
    from autoscout.state_store import JSON_BACKEND
    from autoscout.state_store import BackendSelection
    from autoscout.state_store import Collection
    from autoscout.state_store.json_backend import JsonStateStore

    history = JsonStateStore(night_files, BackendSelection(JSON_BACKEND, "default")).read(Collection.CANDIDATE_HISTORY)
    return history if isinstance(history, list) else []


# ── What the first half decided, book by book ─────────────────────────────


def _records(directory: Path, name: str) -> list[dict[str, Any]]:
    path = directory / name
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [record for record in data if isinstance(record, dict)] if isinstance(data, list) else []


def _key(record: dict[str, Any]) -> str:
    return str(record.get("identity_key", "")).strip()


def _evidence(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    items = []
    for evidence in value:
        if isinstance(evidence, dict):
            items.append(" | ".join(str(evidence.get(name, "")).strip() for name in EVIDENCE_FIELDS))
    return sorted(items)


def _value(name: str, record: dict[str, Any]) -> Any:
    value = record.get(name)
    if name in {"source_evidence"}:
        return _evidence(value)
    if name == "primary_signal":
        return _evidence([value])[0] if isinstance(value, dict) and value else ""
    return value


def _authors(record: dict[str, Any]) -> tuple[str, ...]:
    authors = record.get("primary_authors")
    return tuple(str(author) for author in authors) if isinstance(authors, list) else ()


def _exclusion(record: dict[str, Any]) -> str:
    sources = sorted(
        {str(item.get("source_name", "")).strip() for item in record.get("evidence", []) if isinstance(item, dict)}
        - {""}
    )
    reason = str(record.get("exclusion_reason", "")).strip()
    return f"{reason} ({', '.join(sources)})" if sources else reason


def _source_name(evidence: Any) -> str:
    return str(evidence.get("source_name", "")).strip() if isinstance(evidence, dict) else ""


def _without_left_out(record: dict[str, Any], left_out: frozenset[str], entry: BookRecord) -> dict[str, Any]:
    """*record* with the evidence of the left-out sources removed, marking on *entry* what was seen."""
    if not left_out:
        return record
    kept_record = dict(record)
    for name in ("source_evidence", "evidence"):
        value = record.get(name)
        if not isinstance(value, list):
            continue
        kept = []
        for item in value:
            if _source_name(item) in left_out:
                entry.touched = True
            else:
                kept.append(item)
                entry.evidenced = entry.evidenced or isinstance(item, dict)
        kept_record[name] = kept
    if _source_name(record.get("primary_signal")) in left_out:
        entry.touched = True
        kept_record["primary_signal"] = {}
    earlier = record.get("earlier_source_names")
    if isinstance(earlier, list):
        kept_record["earlier_source_names"] = [name for name in earlier if str(name).strip() not in left_out]
        entry.touched = entry.touched or len(kept_record["earlier_source_names"]) != len(earlier)
    return kept_record


def first_half_records(
    directory: Path, history: Iterable[Any], *, recorded_night: bool, left_out: frozenset[str] = frozenset()
) -> dict[str, BookRecord]:
    """What the pipeline's files in *directory* and *history* say the first half decided about each book.

    For the files a night committed (*recorded_night*), a book a later stage
    took out of the visible candidates is told apart by the record it left:
    a current candidate the pipeline kept that carries an exclusion was
    excluded after descriptions, and its exclusion is not the first half's;
    a Hard Rule hide of a candidate the replay shows visible may be the hide
    after descriptions, which writes the same record, so it is accepted.

    The evidence of the *left_out* sources is removed from every record;
    ``settle_left_out`` then decides what is still compared.
    """
    books: dict[str, BookRecord] = {}

    def book(key: str, record: dict[str, Any]) -> BookRecord:
        entry = books.setdefault(key, BookRecord())
        if not entry.title and record.get("title"):
            entry.title = str(record.get("title", ""))
            entry.authors = _authors(record)
        return entry

    def kept(record: dict[str, Any]) -> dict[str, Any]:
        return _without_left_out(record, left_out, book(_key(record), record)) if left_out else record

    current = _records(directory, PRE_SUPPRESSION_FILE)
    visible = {_key(record) for record in _records(directory, CANDIDATES_FILE)}
    suppressed = {
        _key(record): str(record.get("suppression_reason", "")) for record in _records(directory, SUPPRESSED_FILE)
    }
    hidden = {
        _key(record): str(record.get("hidden_by_rule_id", "")) for record in _records(directory, HIDDEN_BY_RULE_FILE)
    }
    exclusions: dict[str, list[str]] = {}
    later_excluded: set[str] = set()
    current_keys = {_key(record) for record in current}
    for record in _records(directory, EXCLUSIONS_FILE):
        key = _key(record)
        if recorded_night and key in current_keys and key not in visible | set(suppressed) | set(hidden):
            later_excluded.add(key)
            continue
        if left_out and record.get("evidence") and not kept(record)["evidence"]:
            # An exclusion the left-out sources alone gave.
            continue
        exclusions.setdefault(key, []).append(_exclusion(kept(record)))
        book(key, record)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in current:
        grouped.setdefault(_key(record), []).append(kept(record))
    for key, records in grouped.items():
        entry = book(key, records[0])
        # One book is one candidate; a duplicate shows here and its fields as one value per candidate.
        entry.values["candidates"] = len(records)
        for name in CANDIDATE_FIELDS:
            values = [_value(name, record) for record in records]
            entry.values[name] = (
                values[0] if len(values) == 1 else sorted(values, key=lambda value: json.dumps(value, sort_keys=True))
            )
        if key in suppressed:
            disposition = f"suppressed: {suppressed[key]}"
        elif key in hidden:
            disposition = f"hidden by rule {hidden[key]}"
            if recorded_night:
                entry.also_accepted["disposition"] = {VISIBLE}
        elif key in visible:
            disposition = VISIBLE
        elif key in later_excluded:
            disposition = VISIBLE
        else:
            disposition = ROW_CAPPED
        entry.values["disposition"] = disposition
    for key, reasons in exclusions.items():
        entry = books[key]
        entry.values["exclusions"] = sorted(reasons)
        entry.values.setdefault("disposition", EXCLUDED)

    for record in history:
        if not isinstance(record, dict) or not _key(record):
            continue
        entry = book(_key(record), record)
        record = kept(record)
        for name in HISTORY_FIELDS:
            entry.values[HISTORY_PREFIX + name] = _value(name, record)
    if left_out:
        # The left-out sources' books took places in the night's rows that the replay gave to others.
        for entry in books.values():
            if entry.values.get("disposition") in {VISIBLE, ROW_CAPPED}:
                entry.also_accepted.setdefault("disposition", set()).update({VISIBLE, ROW_CAPPED})
    return books


def settle_left_out(night: dict[str, BookRecord], replay: dict[str, BookRecord]) -> None:
    """Leave out, on both sides, what the left-out sources decided.

    A book whose evidence came only from left-out sources is not compared; a
    book that also has other evidence is compared without the fields that
    follow from the whole set of its evidence.
    """
    for key in sorted(set(night) | set(replay)):
        sides = [books[key] for books in (night, replay) if key in books]
        if not any(book.touched for book in sides):
            continue
        if not any(book.evidenced for book in sides):
            night.pop(key, None)
            replay.pop(key, None)
            continue
        for book in sides:
            for name in DERIVED_FROM_EVIDENCE:
                book.values.pop(name, None)


def _field_order(name: str) -> tuple[int, str]:
    order = ["candidates", "disposition", "exclusions", *CANDIDATE_FIELDS]
    order += [HISTORY_PREFIX + name for name in HISTORY_FIELDS]
    return (order.index(name), name) if name in order else (len(order), name)


def compare_nights(
    night: dict[str, BookRecord], replay: dict[str, BookRecord], volatile: Iterable[str] | None = None
) -> tuple[BookDifference, ...]:
    """Every book whose first-half fields differ, in identity-key order, with the fields in a stable order."""
    ignored = frozenset(VOLATILE_FIELDS if volatile is None else volatile)
    differences = []
    for key in sorted(set(night) | set(replay)):
        night_book = night.get(key, BookRecord())
        replay_book = replay.get(key, BookRecord())
        fields = []
        for name in sorted((set(night_book.values) | set(replay_book.values)) - ignored, key=_field_order):
            night_value = night_book.values.get(name)
            replay_value = replay_book.values.get(name)
            if night_value == replay_value:
                continue
            if isinstance(replay_value, str) and replay_value in night_book.also_accepted.get(name, set()):
                continue
            fields.append(FieldDifference(name, night_value, replay_value))
        if fields:
            shown = night_book if night_book.title else replay_book
            differences.append(BookDifference(key, shown.title, shown.authors, tuple(fields)))
    return tuple(differences)


# ── One night ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class NightTask:
    """What replaying one night needs; it crosses into a worker process, so it is plain data."""

    repository: Path
    run_dir: str
    config: str
    held: HeldNight
    evidence: Evidence
    keep_workdir: bool = False


def not_held(run_date: str, run_dir: str) -> NightReplay:
    """The verdict for a date of which Git holds no night."""
    return NightReplay(
        run_date=run_date,
        night=None,
        verdict=Verdict.NOT_REPLAYABLE,
        reason=f"Git holds no night of {run_date} in {run_dir} reachable from HEAD",
    )


def replay_task(task: NightTask) -> NightResult:
    """Replay one night; a failure comes back as a ``NightError``, never raised (an interrupt still is)."""
    held = task.held
    night = held.night
    if task.evidence.reason:
        return NightReplay(
            run_date=night.run_date,
            night=night,
            verdict=Verdict.NOT_REPLAYABLE,
            reason=task.evidence.reason,
            starts=held.starts,
        )
    workdir = Path(tempfile.mkdtemp(prefix="autoscout-night-replay-")).resolve()
    kept = str(workdir) if task.keep_workdir else ""
    try:
        return replace(_replay_in(task, workdir), workdir=kept)
    except ReplayRefused as exc:
        return NightError(night.run_date, night, str(exc), starts=held.starts, workdir=kept)
    except Exception as exc:
        # A failure that is not a verdict must never pass for one (1 is "differs", 3 "not replayable").
        reason = f"the replay failed with {type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        return NightError(night.run_date, night, reason, starts=held.starts, workdir=kept)
    finally:
        if not task.keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)


def _replay_in(task: NightTask, workdir: Path) -> NightReplay:
    _refuse_temporary_directory_inside(task.repository, workdir)
    from autoscout.taped_replay import TapedNightTask
    from autoscout.taped_replay import replay_taped_in

    if isinstance(task, TapedNightTask):
        return replay_taped_in(task, workdir)
    night = task.held.night
    tree = materialize_from_git(task.repository, task.run_dir, task.config, night, workdir)
    replayed_dir, replayed_history = replay_first_half(tree, night.run_date, workdir)
    left_out = frozenset(task.evidence.missing_sources)
    night_books = first_half_records(
        tree.night_files, committed_history(tree.night_files), recorded_night=True, left_out=left_out
    )
    replay_books = first_half_records(replayed_dir, replayed_history, recorded_night=False, left_out=left_out)
    settle_left_out(night_books, replay_books)
    differences = compare_nights(night_books, replay_books)
    return NightReplay(
        run_date=night.run_date,
        night=night,
        verdict=Verdict.DIFFERS if differences else Verdict.IDENTICAL,
        books_compared=len(set(night_books) | set(replay_books)),
        differences=differences,
        left_out_sources=task.evidence.missing_sources,
        starts=task.held.starts,
    )


def _refuse_temporary_directory_inside(top: Path, directory: Path) -> None:
    if directory.resolve().is_relative_to(top.resolve()):
        raise ReplayRefused(f"the temporary directory {directory} is inside the checkout; set TMPDIR elsewhere")


def replay_night(
    repository: Path,
    run_date: str,
    *,
    run_dir: str = DEFAULT_RUN_DIR,
    config: str = DEFAULT_CONFIG,
    keep_workdir: bool = False,
) -> NightResult:
    """Replay the first half of the night of *run_date* from the Git history of *repository*, in this process."""
    top = _repository_top(repository)
    held = {item.night.run_date: item for item in held_nights(top, run_dir)}.get(run_date)
    if held is None:
        return not_held(run_date, run_dir)
    evidence = survey_evidence(top, run_dir, config, [held.night])[0]
    return replay_task(NightTask(top, run_dir, config, held, evidence, keep_workdir))


# ── A range of nights ─────────────────────────────────────────────────────


def default_jobs(nights: int) -> int:
    """One worker per core this process may use, never more than the nights to replay."""
    try:
        cores = len(os.sched_getaffinity(0))
    except AttributeError:
        cores = os.cpu_count() or 1
    return max(1, min(cores, nights))


def replay_nights(
    tasks: Sequence[NightTask],
    *,
    jobs: int,
    progress: Callable[[NightResult, int, int], None] = lambda result, done, total: None,
) -> list[NightResult]:
    """Replay *tasks* and return their results in the order given.

    With more than one job, each night runs in a fresh worker process: a
    replay patches sockets, ``subprocess.Popen`` and environment variables
    for the whole process, so nights cannot share one. A worker that dies is
    an error of its night.
    """
    results: dict[int, NightResult] = {}
    runnable = []
    for index, task in enumerate(tasks):
        if task.evidence.reason:
            results[index] = replay_task(task)
        else:
            runnable.append(index)

    def finished(index: int, result: NightResult) -> None:
        results[index] = result
        progress(result, len(results), len(tasks))

    if jobs <= 1 or len(runnable) <= 1:
        for index in runnable:
            finished(index, replay_task(tasks[index]))
        return [results[index] for index in range(len(tasks))]
    pool = ProcessPoolExecutor(
        max_workers=min(jobs, len(runnable)),
        # Spawned, not forked: a fork copies the parent's threads and locks; one night per process.
        mp_context=multiprocessing.get_context("spawn"),
        max_tasks_per_child=1,
    )
    try:
        futures = {pool.submit(replay_task, tasks[index]): index for index in runnable}
        for future in as_completed(futures):
            index = futures[future]
            try:
                result = future.result()
            except Exception as exc:
                held = tasks[index].held
                result = NightError(
                    held.night.run_date,
                    held.night,
                    f"the worker process of the night stopped: {type(exc).__name__}: {exc}",
                    starts=held.starts,
                )
            finished(index, result)
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    pool.shutdown(wait=True)
    return [results[index] for index in range(len(tasks))]


def range_exit_code(codes: Iterable[int]) -> int:
    """The one exit code of a range: the first of ``EXIT_PRECEDENCE`` that some night ended with."""
    present = set(codes)
    return next((code for code in EXIT_PRECEDENCE if code in present), EXIT_IDENTICAL)


# ── Output ────────────────────────────────────────────────────────────────


def _shown(value: Any) -> str:
    text = "(none)" if value is None else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return text if len(text) <= _SHOWN_VALUE_LIMIT else text[: _SHOWN_VALUE_LIMIT - 1] + "…"


def _first_line(text: str) -> str:
    return text.strip().splitlines()[0] if text.strip() else ""


def night_label(result: NightResult) -> str:
    night = result.night
    if night is None or not night.commit:
        return f"Night {result.run_date}"
    if isinstance(result, NightReplay) and result.tape:
        starts = f", {result.starts} starts taped" if result.starts > 1 else ""
        return (
            f"Night {night.run_date} (whole night from Run Tape {result.tape}, state from {night.parent[:12]}{starts})"
        )
    starts = f", the last of {result.starts} starts" if result.starts > 1 else ""
    return f"Night {night.run_date} (commit {night.commit[:12]}, state from {night.parent[:12]}{starts})"


def verdict_line(result: NightResult) -> str:
    """One night's line: its verdict, or ``error`` with the reason the replay failed."""
    label = night_label(result)
    if isinstance(result, NightError):
        return f"{label}: error: {shown(_first_line(result.reason))}"
    if result.verdict in {Verdict.NOT_REPLAYABLE, Verdict.TAPE_MISS}:
        return f"{label}: {result.verdict.value}: {shown(result.reason)}"
    if result.tape and result.verdict is Verdict.DIFFERS:
        names = ", ".join(difference.partition(":")[0] for difference in result.artifact_differences)
        return f"{label}: {result.verdict.value} ({names})"
    if result.tape:
        return f"{label}: {result.verdict.value} (the outcome and {result.books_compared} artifacts compared)"
    if result.verdict is Verdict.DIFFERS:
        text = f"{result.verdict.value} ({len(result.differences)} of {result.books_compared} books)"
    else:
        text = f"{result.verdict.value} ({result.books_compared} books compared)"
    if result.left_out_sources:
        text += f"; {Verdict.NOT_REPLAYABLE.value}: {', '.join(result.left_out_sources)}"
    return f"{label}: {text}"


def difference_lines(result: NightReplay) -> list[str]:
    """Each book that differs, with each field's night and replay values, in identity-key order."""
    lines = [f"- {difference}" for difference in result.artifact_differences]
    for book in result.differences:
        authors = ", ".join(book.authors) or "unknown author"
        lines.append(f"- {book.title or '(no title)'} by {authors} [{book.identity_key}]")
        for difference in book.fields:
            lines.append(
                f"    {difference.field}: night {_shown(difference.night)}; replay {_shown(difference.replay)}"
            )
    return lines


def render(result: NightReplay) -> str:
    """One night's verdict line and, for ``differs``, each book and field."""
    return "\n".join([verdict_line(result), *difference_lines(result)])


def summary_line(results: Sequence[NightResult]) -> str:
    counts = {verdict: 0 for verdict in Verdict}
    errors = 0
    partial = 0
    for result in results:
        if isinstance(result, NightError):
            errors += 1
            continue
        counts[result.verdict] += 1
        partial += bool(result.left_out_sources)
    # Only a night replayed from its Run Tape can have a Tape Miss.
    taped = any(isinstance(result, NightReplay) and result.tape for result in results)
    verdicts = [verdict for verdict in Verdict if taped or verdict is not Verdict.TAPE_MISS]
    shown = ", ".join(f"{counts[verdict]} {verdict.value}" for verdict in verdicts)
    return f"Nights: {len(results)}; {shown}, {errors} error; {partial} with sources not replayable"


def render_range(results: Sequence[NightResult], *, summary_only: bool = False) -> str:
    """A verdict line per night in date order, the differences of each night that differs, then the summary."""
    lines = [verdict_line(result) for result in results]
    if not summary_only:
        differing = [
            result
            for result in results
            if isinstance(result, NightReplay) and (result.differences or result.artifact_differences)
        ]
        for result in differing:
            lines += ["", f"{night_label(result)}: {result.verdict.value}", *difference_lines(result)]
        if differing:
            lines.append("")
    lines.append(summary_line(results))
    return "\n".join(lines)


def listing_line(held: HeldNight, evidence: Evidence) -> str:
    night = held.night
    line = f"{night.run_date}  commit {night.commit[:12]}  {shown(evidence.describe())}"
    if held.starts > 1:
        line += f"  ({held.starts} starts in Git; the last is replayed)"
    return line


def listing_summary(assessed: Sequence[Evidence]) -> str:
    complete = sum(1 for evidence in assessed if not evidence.reason and not evidence.missing_sources)
    partial = sum(1 for evidence in assessed if not evidence.reason and evidence.missing_sources)
    unreplayable = sum(1 for evidence in assessed if evidence.reason)
    return (
        f"Nights in Git: {len(assessed)}; first half complete {complete}, partial {partial}, "
        f"{Verdict.NOT_REPLAYABLE.value} {unreplayable}"
    )


# ── The command ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Selection:
    """The nights the command names: one date, or a range whose ends may be left out ("" is open)."""

    first: str
    last: str
    single: bool

    def covers(self, run_date: str) -> bool:
        return (not self.first or self.first <= run_date) and (not self.last or run_date <= self.last)

    def describe(self) -> str:
        if self.single:
            return self.first
        return f"{self.first or 'the first night'} to {self.last or 'the last night'}"


def _run_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a date in the form YYYY-MM-DD") from exc


def _selection(value: str) -> Selection:
    if RANGE_SEPARATOR not in value:
        run_date = _run_date(value)
        return Selection(run_date, run_date, single=True)
    first, _, last = value.partition(RANGE_SEPARATOR)
    selection = Selection(_run_date(first) if first else "", _run_date(last) if last else "", single=False)
    if selection.first and selection.last and selection.first > selection.last:
        raise argparse.ArgumentTypeError(f"{value!r} starts after it ends")
    return selection


def _jobs(value: str) -> int:
    try:
        jobs = int(value)
    except ValueError:
        jobs = 0
    if jobs < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number of jobs of at least 1")
    return jobs


EXIT_CODES_HELP = (
    "Exit codes: 0 every night identical; 1 some night differs; 3 some night not replayable; "
    "2 refusal to run (bad arguments, not a Git repository, an empty range) or an error in some night; "
    "4 some night had a Tape Miss. When the nights of a range end differently, the code is chosen in this "
    "order: 2, then 1, then 4, then 3, then 0."
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="replay-night",
        description=(
            "Replay past nights on the code of this checkout, offline and read-only, and say for each whether "
            "it comes out as it did: identical, differs, tape miss, or not replayable. A night whose published "
            "start has a complete Run Tape is replayed whole through the weekly workflow, every model call "
            "answered from the tape; any other night has its first half (finalization and the MVP Pipeline) "
            "replayed from Git. --list says which nights Git and the Run Tapes hold and how completely each "
            "can be replayed, without replaying."
        ),
        epilog=EXIT_CODES_HELP,
    )
    parser.add_argument(
        "nights",
        nargs="?",
        type=_selection,
        default=None,
        help="a night's date YYYY-MM-DD, or a range FROM..TO, both ends included; leave an end out for the first "
        "or the last night Git holds (.. is every night)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="list the nights Git and the Run Tapes hold and how completely each can be replayed",
    )
    parser.add_argument(
        "--first-half",
        action="store_true",
        help="replay only the first half of each night from Git, even when the night has a Run Tape",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="for a range: print only the verdict lines and the summary, not the books that differ",
    )
    parser.add_argument(
        "--jobs",
        type=_jobs,
        default=None,
        help="nights replayed at once, each in its own process (default: one per core, at most the nights)",
    )
    parser.add_argument(
        "--run-dir",
        default=DEFAULT_RUN_DIR,
        help=f"the run and state directory, repository-relative (default {DEFAULT_RUN_DIR})",
    )
    parser.add_argument(
        "--config", default=DEFAULT_CONFIG, help=f"the weekly config, repository-relative (default {DEFAULT_CONFIG})"
    )
    parser.add_argument(
        "--repository", type=Path, default=None, help="the Git repository to read (default: this checkout)"
    )
    parser.add_argument(
        "--keep-workdir",
        action="store_true",
        help="keep each night's temporary replay directory and print where it is",
    )
    return parser


def _list(
    top: Path, run_dir: str, config: str, selection: Selection, chosen: Sequence[HeldNight], taped: Mapping[str, Any]
) -> int:
    """Each night Git or a Run Tape holds, with how completely it replays: the first half and the whole night."""
    from autoscout.taped_replay import taped_listing
    from autoscout.taped_replay import whole_night_start

    if selection.single and not chosen and not taped:
        print(f"{selection.first}  {Verdict.NOT_REPLAYABLE.value}: {not_held(selection.first, run_dir).reason}")
        return EXIT_IDENTICAL
    assessed = survey_evidence(top, run_dir, config, [held.night for held in chosen])
    lines = {held.night.run_date: listing_line(held, evidence) for held, evidence in zip(chosen, assessed, strict=True)}
    for run_date in sorted(set(lines) | set(taped)):
        line = lines.get(run_date, run_date)
        print(f"{line}  {taped_listing(taped[run_date])}" if run_date in taped else line)
    if chosen:
        print(listing_summary(assessed))
    if taped:
        whole = sum(1 for night in taped.values() if whole_night_start(night)[0] is not None)
        print(f"Taped nights: {len(taped)}; whole night replayable {whole}")
    return EXIT_IDENTICAL


def _tasks(
    top: Path,
    run_dir: str,
    config: str,
    chosen: Sequence[HeldNight],
    taped: Mapping[str, Any],
    *,
    keep_workdir: bool,
    adapters: Callable[[Path], Any] | None,
) -> list[NightTask]:
    """One task per night in date order: the whole night from its Run Tape where it has one, else the first half."""
    from autoscout.taped_replay import whole_night_task

    held_dates = {held.night.run_date for held in chosen}
    whole: dict[str, NightTask] = {}
    for run_date, night in taped.items():
        task = whole_night_task(
            top, run_dir, config, night, git_holds=run_date in held_dates, keep_workdir=keep_workdir, adapters=adapters
        )
        if task is not None:
            whole[run_date] = task
    from_git = [held for held in chosen if held.night.run_date not in whole]
    assessed = survey_evidence(top, run_dir, config, [held.night for held in from_git])
    tasks = {
        held.night.run_date: NightTask(top, run_dir, config, held, evidence, keep_workdir)
        for held, evidence in zip(from_git, assessed, strict=True)
    }
    tasks.update(whole)
    return [tasks[run_date] for run_date in sorted(tasks)]


def _report_single(result: NightResult) -> int:
    if result.workdir:
        print(f"Replay directory kept: {result.workdir}")
    if isinstance(result, NightError):
        print(f"replay-night: refused: {shown(result.reason)}", file=sys.stderr)
        return EXIT_REFUSED
    print(render(result))
    return result.exit_code


def _report_range(results: Sequence[NightResult], *, summary_only: bool) -> int:
    for result in results:
        if result.workdir:
            print(f"Replay directory kept for {result.run_date}: {result.workdir}")
        if isinstance(result, NightError):
            print(f"replay-night: error: {night_label(result)}: {shown(result.reason)}", file=sys.stderr)
    print(render_range(results, summary_only=summary_only))
    return range_exit_code(result.exit_code for result in results)


def _progress(result: NightResult, done: int, total: int) -> None:
    outcome = "error" if isinstance(result, NightError) else result.verdict.value
    print(f"replay-night: {result.run_date} {outcome} ({done} of {total})", file=sys.stderr, flush=True)


def main(argv: Sequence[str] | None = None, *, replay_adapters: Callable[[Path], Any] | None = None) -> int:
    """The command; *replay_adapters* builds a taped night's adapters over its private checkout (tests only)."""
    from autoscout.taped_replay import taped_nights

    parser = _parser()
    args = parser.parse_args(argv)
    if args.nights is None and not args.list:
        parser.error("name a night's date or a range FROM..TO, or pass --list")
    selection: Selection = args.nights if args.nights is not None else Selection("", "", single=False)
    repository = args.repository if args.repository is not None else repository_root()
    run_dir = str(PurePosixPath(args.run_dir))
    config = str(PurePosixPath(args.config))
    try:
        top = _repository_top(repository)
        chosen = [held for held in held_nights(top, run_dir) if selection.covers(held.night.run_date)]
        taped = {run_date: night for run_date, night in taped_nights(top).items() if selection.covers(run_date)}
        if args.list:
            if not chosen and not taped and not selection.single:
                raise ReplayRefused(f"Git holds no night of {run_dir} from {selection.describe()}")
            return _list(top, run_dir, config, selection, chosen, taped)
        _refuse_temporary_directory_inside(top, Path(tempfile.gettempdir()))
        tasks = _tasks(
            top,
            run_dir,
            config,
            chosen,
            {} if args.first_half else taped,
            keep_workdir=args.keep_workdir,
            adapters=replay_adapters,
        )
        if selection.single:
            return _report_single(replay_task(tasks[0]) if tasks else not_held(selection.first, run_dir))
        if not tasks:
            raise ReplayRefused(f"Git holds no night of {run_dir} from {selection.describe()}")
        jobs = args.jobs if args.jobs is not None else default_jobs(len(tasks))
        results = replay_nights(tasks, jobs=jobs, progress=_progress)
    except ReplayRefused as exc:
        print(f"replay-night: refused: {shown(str(exc))}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as exc:
        # A failure that is not a verdict must never exit with the code of one.
        print(shown(f"replay-night: refused: the replay failed with {type(exc).__name__}: {exc}"), file=sys.stderr)
        print(shown(traceback.format_exc()), file=sys.stderr)
        return EXIT_REFUSED
    return _report_range(results, summary_only=args.summary)


if __name__ == "__main__":
    raise SystemExit(main())

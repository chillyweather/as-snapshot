"""Saved results on the Run Tape: what a pass that is not traffic of the run process gave the night (#1367).

Some passes of a night cannot be taped as traffic: the Publishers
Marketplace deals pass and the Publishers Weekly issue pass read a mailbox,
and a Kirkus pre-collection result may come from its own timer before the
night. Each is a :class:`SavedInput`: its name (the question), how a verdict
names it, whether a weekly config has it, and the files in its machine-local
directory that the rest of the night reads after it. The answer is a
:class:`SavedResult`: whether the pass ran in this start, the report it gave
the workflow (a failed, partial, stale or missing outcome included), and the
content of those files as the workflow found them when it received the result.

The workflow asks for a saved result at the place it receives the pass's
result:

- :func:`received` wraps a pass the workflow runs and waits for: in a night
  it runs the pass and records what it gave; in a Night Replay it runs
  nothing and gives back what the night received.
- :func:`replayed` and :func:`save` are its two halves, for a pass whose
  result arrives elsewhere than where it starts (the Kirkus pass runs beside
  capture, or not at all when its own timer already ran it).

In a replay, :func:`answering_saved_results` gives the answers from the tape
and puts each pass's files back where the night left them, only ever inside
the replay's own directories. :func:`missing_results` says, before a replay
runs, which passes a night's config has that its tape holds no saved result of.

Whether a night had the Housedb passes and the Amazon list history (#1368) is a
fact of the machine it ran on, not of its config: these are
:data:`MACHINE_INPUTS`. The night saves an answer for each wherever it
reaches the stage, "not configured on this machine" and "skipped" included,
and a replay decides from that answer alone, never from its own machine. A
tape that lacks one is found when the replay asks for it, so a night that
stopped before the stage still replays. Two of them keep no files: the Housedb
catalogue stage and the Amazon List Marks save the answers they were given
inside the stage (:attr:`SavedResult.answers`, :mod:`autoscout.saved_lookups`),
and a replay runs the stage on them.

An input added later is one more :class:`SavedInput` and a call of
:func:`received`, or of :func:`replayed` and :func:`save`, where the workflow
receives it.

A saved result holds what the pass gave, so Publishers Marketplace deal text,
Publishers Weekly issue text and Ourhouse's Housedb requests: it lives only on the
machine-local tape.
"""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from typing import Protocol

from autoscout import elapsed_time
from autoscout.run_tape import SAVED_RESULT

# -- The inputs ----------------------------------------------------------------------


@dataclass(frozen=True)
class SavedInput:
    """One input of a night that is replayed from its saved result.

    ``name`` is the pass's stage name and the question its result is found
    by; ``label`` is how a verdict names it. ``configured`` says whether a
    weekly config has the pass, as the workflow decides it; a machine input
    (:data:`MACHINE_INPUTS`) is on every config. ``files`` maps a weekly
    config to the files the rest of the night reads after the pass, each
    under a key that stays the same when a path changes; it never raises.
    """

    name: str
    label: str
    configured: Callable[[Path], bool]
    files: Callable[[Path], Mapping[str, Path]]


def _weekly_source(config_path: Path, family: str, methods: frozenset[str]) -> Mapping[str, Any] | None:
    """The weekly config's source of *family*, with its portfolio resolved, as capture reads it."""
    from autoscout.config import resolve_weekly_portfolio_or_raise

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        config = resolve_weekly_portfolio_or_raise(raw, config_path) if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return None
    sources = config.get("sources", []) if isinstance(config, Mapping) else []
    return next(
        (
            source
            for source in sources
            if isinstance(source, Mapping)
            and (source.get("contract_family") == family or source.get("extraction_method") in methods)
        ),
        None,
    )


def _pm_configured(config_path: Path) -> bool:
    from autoscout.pm_precollection import pm_config_path

    return pm_config_path(config_path).is_file()


def _pm_files(config_path: Path) -> dict[str, Path]:
    """The deals result capture reads and, when logline descriptions are on, their cache beside it."""
    from autoscout import pm_deal_capture
    from autoscout.pm_logline_description import CACHE_FILENAME
    from autoscout.pm_logline_description import config_enabled

    source = _weekly_source(config_path, pm_deal_capture.FAMILY, pm_deal_capture.METHODS)
    if source is None:
        return {}
    try:
        collection = pm_deal_capture.collection_path(config_path, dict(source))
    except pm_deal_capture.PmDealCaptureError:
        return {}
    files = {"collection": collection}
    if config_enabled(config_path):
        files["logline_cache"] = collection.parent / CACHE_FILENAME
    return files


def _pw_configured(config_path: Path) -> bool:
    from autoscout.pw_precollection import pw_config_path

    return pw_config_path(config_path).is_file()


def _pw_files(config_path: Path) -> dict[str, Path]:
    """The issue result capture reads, and the descriptions prepared from the issues, when declared."""
    from autoscout import pw_issue_capture

    source = _weekly_source(config_path, pw_issue_capture.FAMILY, pw_issue_capture.METHODS)
    if source is None:
        return {}
    try:
        files = {"collection": pw_issue_capture.collection_path(config_path, dict(source))}
    except pw_issue_capture.PwIssueCaptureError:
        return {}
    descriptions = pw_issue_capture.descriptions_path(config_path, dict(source))
    if descriptions is not None:
        files["descriptions"] = descriptions
    return files


def _kirkus_source(config_path: Path) -> dict[str, Any] | None:
    """The Kirkus source the weekly run starts its pass for, or ``None``; never raises."""
    from autoscout.config import resolve_weekly_portfolio_or_raise
    from autoscout.kirkus_precollection import configured_source

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        return configured_source(resolve_weekly_portfolio_or_raise(raw, config_path)) if isinstance(raw, dict) else None
    except Exception:
        return None


def _kirkus_configured(config_path: Path) -> bool:
    return _kirkus_source(config_path) is not None


def _kirkus_files(config_path: Path) -> dict[str, Path]:
    """The result capture reads and the attempt record it names a failed refresh from."""
    from autoscout import kirkus_listing

    source = _kirkus_source(config_path)
    if source is None:
        return {}
    collection = kirkus_listing.collection_path(config_path, source)
    attempt = kirkus_listing.attempt_path(config_path, source)
    return {key: path for key, path in (("collection", collection), ("attempt", attempt)) if path is not None}


def _on_this_machine(config_path: Path) -> bool:
    """A machine input is on every config: whether the night had it is in its saved answer."""
    return True


def _housedb_files(config_path: Path) -> dict[str, Path]:
    """The rights-request cache the marks stage reads after the Housedb pass, where this machine keeps it."""
    from autoscout.housedb_rights_cache import cache_path

    try:
        return {"cache": cache_path()}
    except Exception:
        return {}


def _no_files(config_path: Path) -> dict[str, Path]:
    return {}


PM = SavedInput("pm-precollection", "the Publishers Marketplace deals pass", _pm_configured, _pm_files)
PW = SavedInput("pw-precollection", "the Publishers Weekly issue pass", _pw_configured, _pw_files)
KIRKUS = SavedInput("kirkus-precollection", "the Kirkus pre-collection", _kirkus_configured, _kirkus_files)
HOUSEDB = SavedInput("housedb-precollection", "the Housedb rights-request pull", _on_this_machine, _housedb_files)
HOUSEDB_CATALOGUE = SavedInput("housedb-catalogue", "the Housedb catalogue check", _on_this_machine, _no_files)
AMAZON_LISTS = SavedInput("amazon-lists", "the Amazon list history", _on_this_machine, _no_files)

# The inputs a weekly config decides, in the order the night receives them; checked before a replay runs.
SAVED_INPUTS: tuple[SavedInput, ...] = (KIRKUS, PM, PW)
# The inputs whether a night had them is a fact of its machine (#1368), in the order the night receives them.
MACHINE_INPUTS: tuple[SavedInput, ...] = (HOUSEDB, HOUSEDB_CATALOGUE, AMAZON_LISTS)

# The most a saved result's files may hold. Reading and compressing them is the time saving
# adds to the night; a larger result is not saved and the tape is incomplete (#1368).
MAX_SAVED_FILE_BYTES = 32 * 1024 * 1024


# -- The answer ----------------------------------------------------------------------


@dataclass(frozen=True)
class SavedResult:
    """What a pass gave the night: whether it ran in this start, its report, and its files (``None``: absent).

    ``answers`` holds what a stage was told inside it, when that is its
    result rather than files (#1368): the Housedb catalogue's lookups, the
    Amazon list history's reads. ``None`` for every other pass.
    """

    ran: bool
    report: dict[str, Any] | None
    files: dict[str, str | None]
    answers: dict[str, Any] | None = None

    def answer(self) -> dict[str, Any]:
        """The answer as the tape keeps it."""
        kept: dict[str, Any] = {"ran": self.ran, "report": self.report, "files": dict(self.files)}
        if self.answers is not None:
            kept["answers"] = self.answers
        return kept

    @classmethod
    def from_answer(cls, answer: Mapping[str, Any]) -> SavedResult:
        report = answer.get("report")
        files = answer.get("files")
        answers = answer.get("answers")
        return cls(
            ran=answer.get("ran") is True,
            report=dict(report) if isinstance(report, Mapping) else None,
            files={str(key): value for key, value in files.items() if value is None or isinstance(value, str)}
            if isinstance(files, Mapping)
            else {},
            answers=dict(answers) if isinstance(answers, Mapping) else None,
        )


class SavedResultTooLarge(Exception):
    """A saved result whose files hold more than :data:`MAX_SAVED_FILE_BYTES`: it is not read, nor saved."""


def snapshot(saved_input: SavedInput, config_path: Path) -> dict[str, str | None]:
    """The content of the input's files as they are now; raises when one cannot be read as text, or all are too large.

    The sizes are checked before anything is read, so a result too large to
    save costs the night no more than a look at its files.
    """
    paths = saved_input.files(config_path)
    sizes = []
    for path in paths.values():
        with contextlib.suppress(FileNotFoundError):
            sizes.append(path.stat().st_size)
    if sum(sizes) > MAX_SAVED_FILE_BYTES:
        raise SavedResultTooLarge(saved_input.name)
    files: dict[str, str | None] = {}
    for key, path in paths.items():
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            files[key] = None
            continue
        files[key] = data.decode("utf-8")
    return files


class SavedResultRefused(Exception):
    """A saved result that cannot be put back: one of its files would land outside the replay's own directories."""


def _roots(roots: Path | Sequence[Path]) -> tuple[Path, ...]:
    return (roots,) if isinstance(roots, Path) else tuple(roots)


def outside(saved_input: SavedInput, config_path: Path, roots: Path | Sequence[Path]) -> list[Path]:
    """The input's files that resolve outside every one of *roots*: a replay never writes them."""
    bases = [root.resolve() for root in _roots(roots)]
    return [
        path
        for path in saved_input.files(config_path).values()
        if not any(path.resolve().is_relative_to(base) for base in bases)
    ]


def restore(
    saved_input: SavedInput, config_path: Path, files: Mapping[str, str | None], roots: Path | Sequence[Path]
) -> None:
    """Put the input's files back as *files* has them, under *roots* only; a file saved as absent is removed.

    *roots* is the closed list of the replay's own directories: its private
    checkout and the machine-local directories moved beside it.
    """
    if outside(saved_input, config_path, roots):
        raise SavedResultRefused(f"{saved_input.label} keeps its files outside the replay's own directories")
    for key, path in saved_input.files(config_path).items():
        if key not in files:
            continue
        content = files[key]
        if content is None:
            path.unlink(missing_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8"))


# -- Recording -----------------------------------------------------------------------


class SavedResultRecorder(Protocol):
    """What a Run Tape recorder offers a pass's seam; neither method may raise."""

    def save_result(self, name: str, answer: Mapping[str, Any], *, sent_at: datetime, seconds: float) -> None: ...

    def lost_result(self) -> None: ...


def save(
    recorder: SavedResultRecorder | None,
    saved_input: SavedInput,
    config_path: Path,
    *,
    ran: bool,
    report: Mapping[str, Any] | None,
    seconds: object = 0.0,
    answers: Mapping[str, Any] | None = None,
) -> None:
    """Record what *saved_input* gave the night, with its files as they are now; never raises.

    *seconds* is how long the pass took; *answers* is what a stage was told
    inside it (:attr:`SavedResult.answers`). Nothing happens without a
    recorder or for an input the config does not have. A result that cannot
    be read or kept, or whose files are larger than
    :data:`MAX_SAVED_FILE_BYTES`, leaves the tape incomplete and the night as it was.
    """
    if recorder is None:
        return
    try:
        if not saved_input.configured(config_path):
            return
        kept = dict(report) if report is not None else None
        inside = dict(answers) if answers is not None else None
        answer = SavedResult(ran=ran, report=kept, files=snapshot(saved_input, config_path), answers=inside).answer()
        took = max(0.0, float(seconds)) if isinstance(seconds, int | float) and not isinstance(seconds, bool) else 0.0
        sent_at = elapsed_time.utc_now() - timedelta(seconds=took)
    except Exception:
        with contextlib.suppress(Exception):
            recorder.lost_result()
        return
    with contextlib.suppress(Exception):
        recorder.save_result(saved_input.name, answer, sent_at=sent_at, seconds=took)


# -- Answering -----------------------------------------------------------------------


class SavedResultResponder(Protocol):
    """What a Night Replay offers a pass's seam: the night's answer, or a raise that ends the replay.

    ``miss`` and ``unreplayable`` give the exception that ends the replay as a
    Tape Miss of *question*, or as not replayable for *reason*; neither raises.
    """

    def answer_saved_result(self, saved_input: SavedInput) -> dict[str, Any]: ...

    def miss(self, question: str) -> BaseException: ...

    def unreplayable(self, reason: str) -> BaseException: ...


_RESPONDERS: list[tuple[SavedResultResponder, tuple[Path, ...]]] = []
_LOCK = threading.Lock()


@contextlib.contextmanager
def answering_saved_results(
    responder: SavedResultResponder, roots: Path | Sequence[Path]
) -> Iterator[SavedResultResponder]:
    """Answer every saved result of this process from *responder* until the block ends; no pass runs.

    Each pass's files are put back under *roots*, the closed list of the
    replay's own directories, and nowhere else.
    """
    with _LOCK:
        if _RESPONDERS:
            raise RuntimeError("the saved results of this process are already answered by a replay")
        _RESPONDERS.append((responder, _roots(roots)))
    try:
        yield responder
    finally:
        with _LOCK:
            _RESPONDERS.clear()


def _current() -> tuple[SavedResultResponder, tuple[Path, ...]] | None:
    with _LOCK:
        return _RESPONDERS[0] if _RESPONDERS else None


def replaying() -> bool:
    """Whether this process is in a Night Replay: a machine fact is then the night's, never this machine's."""
    return _current() is not None


def unanswered(question: str) -> BaseException:
    """The exception that ends a replay at *question*, which the tape holds no answer for (a Tape Miss)."""
    current = _current()
    if current is None:
        return RuntimeError("no replay answers saved results in this process")
    return current[0].miss(question)


def replayed(saved_input: SavedInput, config_path: Path) -> SavedResult | None:
    """In a Night Replay, what *saved_input* gave the night, with its files put back.

    ``None`` outside a replay, and for an input the config does not have:
    the workflow then decides as a night does, and records nothing. A result
    whose files would land outside the replay's own directories ends the
    replay as not replayable.
    """
    current = _current()
    if current is None or not saved_input.configured(config_path):
        return None
    responder, roots = current
    result = SavedResult.from_answer(responder.answer_saved_result(saved_input))
    try:
        restore(saved_input, config_path, result.files, roots)
    except SavedResultRefused as exc:
        raise responder.unreplayable(
            f"cannot replay {saved_input.label} ({saved_input.name}): its files lie outside the replay's own directories"
        ) from exc
    return result


def raised_again(raised: Mapping[str, Any] | str) -> Exception:
    """The exception the night's stage met, for a replay to raise in its place (#1368, #1365).

    *raised* is the recorded failure (:mod:`autoscout.recorded_failure`), so
    the replay raises the same class with the same message. A failure that
    was not recordable keeps only its class name, and comes back as a
    stand-in of that name: a stage that records ``type(exc).__name__``
    records the same name in the replay.
    """
    from autoscout.recorded_failure import raised_again as rebuilt

    return rebuilt(raised)


def as_pass(result: SavedResult) -> Callable[..., dict[str, Any]]:
    """A pass that runs nothing and gives the night's report: a replay's stand-in for a pass started beside capture."""

    def collect(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return dict(result.report or {})

    return collect


def received(
    recorder: SavedResultRecorder | None,
    saved_input: SavedInput,
    config_path: Path,
    run_pass: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """The report of a pass the workflow runs and waits for: run and recorded, or in a replay, the night's."""
    saved = replayed(saved_input, config_path)
    if saved is not None:
        return dict(saved.report or {})
    started = elapsed_time.monotonic()
    report = run_pass()
    save(recorder, saved_input, config_path, ran=True, report=report, seconds=elapsed_time.monotonic() - started)
    return report


# -- Before a replay -----------------------------------------------------------------


def held_results(manifest: Mapping[str, Any]) -> frozenset[str]:
    """The names of the passes whose saved result a tape's manifest counts."""
    counts = manifest.get("stage_counts")
    if not isinstance(counts, Mapping):
        return frozenset()
    return frozenset(
        str(stage)
        for stage, kinds in counts.items()
        if isinstance(kinds, Mapping) and isinstance(kinds.get(SAVED_RESULT), int) and kinds[SAVED_RESULT] > 0
    )


def missing_results(manifest: Mapping[str, Any], config_path: Path) -> list[SavedInput]:
    """The inputs the night's config *config_path* has whose saved result the tape of *manifest* lacks."""
    held = held_results(manifest)
    return [
        saved_input
        for saved_input in SAVED_INPUTS
        if saved_input.name not in held and saved_input.configured(config_path)
    ]


__all__ = [
    "AMAZON_LISTS",
    "HOUSEDB",
    "HOUSEDB_CATALOGUE",
    "KIRKUS",
    "MACHINE_INPUTS",
    "MAX_SAVED_FILE_BYTES",
    "PM",
    "PW",
    "SAVED_INPUTS",
    "SavedInput",
    "SavedResult",
    "SavedResultRecorder",
    "SavedResultRefused",
    "SavedResultResponder",
    "SavedResultTooLarge",
    "answering_saved_results",
    "as_pass",
    "held_results",
    "missing_results",
    "outside",
    "raised_again",
    "received",
    "replayed",
    "replaying",
    "restore",
    "save",
    "snapshot",
    "unanswered",
]

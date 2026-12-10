"""Night Replay of a taped night: the whole night, with every model call answered from its Run Tape (#1363).

A night whose published start recorded a complete Run Tape (#1362) is
replayed whole, not only its first half: the weekly workflow runs through its
existing entry (:func:`autoscout.weekly_workflow.run_weekly_workflow`) on the
code of the current checkout, with

- the night's adapters, built by the same factory a run uses
  (:func:`production_replay_adapters`), then made to replay
  (:func:`replaying`): the no-op repository adapter, so no lock, commit or
  push; a clock fixed at the date the night ran as; a presentation that only
  follows the stage; no code gate and no Stage 0 probe; and no Run Tape of its
  own;
- every model call answered from the tape at the model client
  (:func:`autoscout.model_client.answering_model_calls`), the one place a
  night's calls were recorded, so no model runs and no process starts for a
  call;
- the PM, PW and Kirkus passes answered from their saved results
  (:func:`autoscout.saved_results.answering_saved_results`, #1367) where the
  night received them, their files put back into the private checkout, so
  no pass runs; a night whose config has a pass its tape holds no saved
  result of is not replayable, decided before the workflow runs;
- the Housedb pull, the Housedb catalogue check and the Amazon list history
  answered from their saved results too (#1368): whether the night's machine
  had Housedb is taken from the tape, never from this machine, the Housedb cache is
  put back into the replay's own Housedb directory, and the catalogue's lookups
  and the history's reads are answered inside their stages; a tape that holds
  no saved result of one of them makes the night not replayable when the
  replay asks for it;
- a private copy of state and configs taken from Git at the manifest's state
  commit, in a temporary directory outside the checkout, on a private State
  Store (the history replay's, :mod:`autoscout.night_replay`), and the
  machine-local data directories moved into that directory, so the
  production State Store and the live checkout are never written;
- every connection that is not to the local machine, every host name lookup
  of another machine and every child process refused (:func:`refusing_outside_machine`).

- every HTTP request answered from the tape's web tape (#1364,
  :func:`autoscout.web_tape.replaying_web_requests`), one to the local
  machine included, so nothing connects; the environment variables that
  decided which questions the night asked are set as the night had them, and
  each credential the night had is a fixed placeholder, read nowhere else
  (#1366); a question is looked up cleaned of credentials, as the night's
  was stored.

A question the tape has no answer for is a Tape Miss (:class:`TapeMiss`): the
replay of that night ends there, and the verdict names the stage and a summary
of the question. It never falls through to a real call or to a guess. A
model call the tape does not hold, a web request it does not hold (named by
its URL) and a process are all Tape Misses. A tape that holds web requests is
not replayable without VCR.py, for the reason the recorder logs. :class:`TapeMiss` is a
``BaseException``, so a stage that isolates its sources' failures cannot
swallow it, and once one is met every later question is a miss too.

The result is compared with what the night published (the published start's
commit) by the artifact parity comparer of the gate
(:func:`autoscout.artifact_parity.compare_dirs`): the review, the Scouting
Candidates, the Source Mentions and the Candidate History export, with the
fields of ``VOLATILE_FIELDS`` left out, and the run's outcome with the one
the manifest recorded.
"""

from __future__ import annotations

import contextlib
import io
import ipaddress
import json
import os
import socket
import subprocess
import threading
import traceback
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from datetime import datetime
from pathlib import Path
from pathlib import PurePosixPath
from typing import TYPE_CHECKING
from typing import Any

from autoscout import elapsed_time
from autoscout import night_replay
from autoscout import saved_results
from autoscout.artifact_parity import compare_dirs
from autoscout.budget_stop import WORKFLOW_LOG
from autoscout.budget_stop import logged_in_stage
from autoscout.budget_stop import night_log
from autoscout.budget_stop import stopped_at_budget
from autoscout.model_client import answering_model_calls
from autoscout.night_replay import CONFIG_DIR
from autoscout.night_replay import Evidence
from autoscout.night_replay import HeldNight
from autoscout.night_replay import NightCommit
from autoscout.night_replay import NightReplay
from autoscout.night_replay import NightTask
from autoscout.night_replay import ReplayRefused
from autoscout.night_replay import ReplayTree
from autoscout.night_replay import Verdict
from autoscout.run_tape import MODEL_CALL
from autoscout.run_tape import REPLAY_ENVIRONMENT
from autoscout.run_tape import SAVED_RESULT
from autoscout.run_tape import TAPE_DIRECTORY
from autoscout.run_tape import WEB_REQUEST
from autoscout.run_tape import TapedNight
from autoscout.run_tape import TapedStart
from autoscout.run_tape import TapeReader
from autoscout.run_tape import TapeRefused
from autoscout.run_tape import list_taped_nights
from autoscout.run_tape import open_tape
from autoscout.run_tape import saved_result_question
from autoscout.run_tape import thread_stage
from autoscout.state_store.layout import CANDIDATE_HISTORY_DIR
from autoscout.state_store.layout import CANDIDATE_HISTORY_FILE
from autoscout.tape_secrets import night_credentials
from autoscout.tape_secrets import replay_credentials
from autoscout.toolchain_preflight import STAGE_ZERO_NAME
from autoscout.virtual_time import CHECKPOINTS_FIELD
from autoscout.virtual_time import VirtualClock

if TYPE_CHECKING:
    from autoscout.weekly_workflow import WeeklyWorkflowAdapters

# What a taped night is compared on: the review, the Scouting Candidates, the
# Source Mentions and the Candidate History export (one file, or its shards).
TAPED_ARTIFACTS: tuple[str, ...] = (
    "weekly-review.html",
    "scouting-candidates.json",
    "source-mentions.json",
    CANDIDATE_HISTORY_FILE,
)
# The artifacts whose records are candidates or mentions, and the one whose records are Candidate History.
_CANDIDATE_RECORDS = frozenset({"scouting-candidates.json", "source-mentions.json"})

# How the listing names the kinds of question a tape holds.
_KIND_NAMES = {MODEL_CALL: "model calls", WEB_REQUEST: "web requests", SAVED_RESULT: "saved results"}
_PROMPT_SHOWN = 120
# How the web tape names a request it holds no answer for, and a body it lost (autoscout.web_tape).
_WEB_REQUEST_QUESTION = "a web request "
_LOST_BODY = "its answer's body is missing from the tape"

# The machine-local directories a run reads or writes outside its state, moved into the replay's own directory.
_PRIVATE_DIRECTORIES = {
    "AUTOSCOUT_REVIEW_CARDS_DIR": "review-cards",
    "AUTOSCOUT_AMAZON_LISTS_DIR": "amazon-lists",
    "AUTOSCOUT_HOUSEDB_CACHE_DIR": "housedb",
}

AdapterFactory = Callable[[Path], "WeeklyWorkflowAdapters"]


# ── The Tape Miss ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Miss:
    """A question the tape had no answer for, and the stage that asked it.

    ``unreplayable`` marks the question of a saved result the tape never held
    (#1368): the night is then not replayable, for the reason in ``question``.
    ``new_request`` marks a model call or a web request the tape does not
    hold, the questions a stage that went on past its time budget asks (#1369).
    """

    stage: str
    question: str
    unreplayable: bool = False
    new_request: bool = False

    def describe(self) -> str:
        return self.question if self.unreplayable else f"at stage {self.stage}: {self.question}"


class TapeMiss(BaseException):
    """A question the Run Tape has no answer for; it ends the night's replay.

    A ``BaseException``, so that a stage which isolates a source's failure
    cannot swallow it and carry on.
    """

    def __init__(self, miss: Miss) -> None:
        super().__init__(miss.describe())
        self.miss = miss


class TapeAnswers:
    """The answers of one tape, given out to the replay's questions; thread-safe.

    An answer is found by its question, and a question asked again gets the
    next answer recorded for it. The stage is the one the run last announced,
    as the recorder counted it.
    """

    def __init__(self, tape: TapeReader, stage: str = STAGE_ZERO_NAME) -> None:
        self._tape = tape
        self._stage = stage
        self._misses: list[Miss] = []
        self._lock = threading.Lock()
        # The replay's virtual clock (#1369): each answer given moves the asking thread's clock to its end.
        self.clock = VirtualClock.of_manifest(tape.manifest)
        # How many answers of each kind each stage was given, to tell where the night's stage stopped.
        self._given: dict[tuple[str, str], int] = {}

    def enter_stage(self, stage: str) -> None:
        with self._lock:
            self._stage = str(stage)

    @property
    def tape(self) -> TapeReader:
        return self._tape

    @property
    def stage(self) -> str:
        """The stage a question is asked in: the one bound to the asking thread, or the run's (#1364)."""
        bound = thread_stage()
        if bound is not None:
            return bound
        with self._lock:
            return self._stage

    def answer_model_call(self, question: dict[str, Any], *, purpose: str) -> dict[str, Any]:
        """The recorded answer to *question*; a :class:`TapeMiss` when the tape has none, or the replay has ended."""
        with self._lock:
            ended = bool(self._misses)
            call = None if ended else self._tape.next_answer(MODEL_CALL, question)
            if call is not None:
                self._count(call.stage, MODEL_CALL)
        if call is None:
            # Named as the tape would have stored it: without a credential (#1366).
            summary = model_question_summary(self._tape.scrubber.question(question), purpose)
            raise self._ended(summary, unreplayable=False, new_request=True)
        self.clock.answered(call.sent_at, call.seconds)
        return call.answer

    def web_answer_reached(self, times: Mapping[str, Any], point: str) -> None:
        """A web answer of the asking thread's stage reached *point* (#1369): counted when given, timed after."""
        from autoscout.web_tape import ANSWER_GIVEN
        from autoscout.web_tape import ANSWER_HEADERS

        if point == ANSWER_GIVEN:
            stage = self.stage
            with self._lock:
                self._count(stage, WEB_REQUEST)
            return
        try:
            sent_at = datetime.fromisoformat(str(times.get("sent_at")))
            seconds = float(times.get("headers_seconds" if point == ANSWER_HEADERS else "seconds") or 0.0)
        except (TypeError, ValueError):
            return
        self.clock.answered(sent_at, seconds)

    def _count(self, stage: str, kind: str) -> None:
        """Count one answer of *kind* given in *stage*; called under the lock."""
        self._given[(stage, kind)] = self._given.get((stage, kind), 0) + 1

    def stage_answered(self, stage: str) -> bool:
        """Whether *stage* was given every model call and web request the night's tape holds for it."""
        counts = self._tape.manifest.get("stage_counts")
        recorded = counts.get(stage) if isinstance(counts, Mapping) else None
        recorded = recorded if isinstance(recorded, Mapping) else {}
        with self._lock:
            return all(
                self._given.get((stage, kind), 0) >= int(recorded.get(kind) or 0) for kind in (MODEL_CALL, WEB_REQUEST)
            )

    def answer_saved_result(self, saved_input: saved_results.SavedInput) -> dict[str, Any]:
        """What *saved_input* gave the night (#1367); a :class:`TapeMiss` when the tape has none, or the replay has ended.

        A saved result the manifest does not count at all is not a Tape Miss:
        the tape never held it, so the night is not replayable (#1368).
        """
        with self._lock:
            ended = bool(self._misses)
            call = None if ended else self._tape.next_answer(SAVED_RESULT, saved_result_question(saved_input.name))
        if call is None and not ended and saved_input.name not in saved_results.held_results(self._tape.manifest):
            raise self.unreplayable(f"holds no saved result of {saved_input.label} ({saved_input.name})")
        if call is None:
            raise self.miss(f"the saved result of {saved_input.label}")
        return call.answer

    def miss(self, question: str, stage: str | None = None) -> TapeMiss:
        """Note that *question* had no answer, in *stage* or the current one; the exception to raise for it."""
        return self._ended(question, unreplayable=False, stage=stage)

    def web_miss(self, question: str, stage: str) -> TapeMiss:
        """Note that the web question *question* of *stage* had no answer (#1369).

        A request the stage's cassette does not hold is a new request; a read
        beyond the part of a body the night read, or a body the tape lost, is not.
        """
        new_request = question.startswith(_WEB_REQUEST_QUESTION) and _LOST_BODY not in question
        return self._ended(question, unreplayable=False, stage=stage, new_request=new_request)

    def unreplayable(self, reason: str) -> TapeMiss:
        """Note that the night is not replayable for *reason*; the exception that ends its replay."""
        return self._ended(reason, unreplayable=True)

    def _ended(
        self, question: str, *, unreplayable: bool, stage: str | None = None, new_request: bool = False
    ) -> TapeMiss:
        with self._lock:
            miss = Miss(self._stage if stage is None else stage, question, unreplayable, new_request)
            self._misses.append(miss)
        return TapeMiss(miss)

    @property
    def first_miss(self) -> Miss | None:
        with self._lock:
            return self._misses[0] if self._misses else None


def model_question_summary(question: Mapping[str, Any], purpose: str) -> str:
    """A model call's question in one line: what it is for, the model it asked and the start of its prompt."""
    model = " ".join(str(question.get(name) or "") for name in ("backend", "model")).strip()
    effort = str(question.get("reasoning_effort") or "")
    prompt = " ".join(str(question.get("prompt") or "").split())
    shown = prompt if len(prompt) <= _PROMPT_SHOWN else prompt[: _PROMPT_SHOWN - 1] + "…"
    text = f"a {purpose} model call to {model or 'the default model'}"
    if effort:
        text += f" at {effort} effort"
    text += f", prompt {json.dumps(shown, ensure_ascii=False)}"
    files = [str(item.get("name", "")) for item in question.get("input_files") or [] if isinstance(item, Mapping)]
    if files:
        text += f", input files {', '.join(files)}"
    return text


# ── Nothing leaves the machine ────────────────────────────────────────────


def _local_host(host: Any) -> bool:
    if host is None:
        return True
    text = host.decode("utf-8", "replace") if isinstance(host, bytes) else str(host)
    text = text.strip().lower().rstrip(".")
    if text in {"", "localhost", "localhost.localdomain"} or text.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(text.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _local_address(family: Any, address: Any) -> bool:
    if family == getattr(socket, "AF_UNIX", object()) or isinstance(address, str | bytes):
        return True
    return isinstance(address, tuple) and bool(address) and _local_host(address[0])


def _shown_address(address: Any) -> str:
    if isinstance(address, tuple) and len(address) >= 2:
        return f"{address[0]}:{address[1]}"
    return repr(address)


@contextlib.contextmanager
def refusing_outside_machine(answers: TapeAnswers) -> Iterator[None]:
    """Refuse every connection to another machine, lookup of another machine's name and child process.

    Each refusal is a Tape Miss of the current stage: the code asked the
    outside world something the tape holds no answer for. Connections to the
    local machine (loopback addresses, ``localhost``, Unix sockets) are
    allowed.
    """
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    create_connection = socket.create_connection
    getaddrinfo = socket.getaddrinfo

    def refused_connect(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _local_address(self.family, address):
            raise answers.miss(f"a connection to {_shown_address(address)}")
        return connect(self, address, *args, **kwargs)

    def refused_connect_ex(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _local_address(self.family, address):
            raise answers.miss(f"a connection to {_shown_address(address)}")
        return connect_ex(self, address, *args, **kwargs)

    def refused_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _local_address(None, address):
            raise answers.miss(f"a connection to {_shown_address(address)}")
        return create_connection(address, *args, **kwargs)

    def refused_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not _local_host(host):
            raise answers.miss(f"a lookup of the host name {host!r}")
        return getaddrinfo(host, *args, **kwargs)

    class RefusedPopen(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            self._child_created = False
            program = args[0] if isinstance(args, list | tuple) and args else args
            raise answers.miss(f"a process {Path(str(program)).name}")

    patches: list[tuple[Any, str, Any]] = [
        (socket.socket, "connect", refused_connect),
        (socket.socket, "connect_ex", refused_connect_ex),
        (socket, "create_connection", refused_create_connection),
        (socket, "getaddrinfo", refused_getaddrinfo),
        (subprocess, "Popen", RefusedPopen),
    ]
    saved = [(owner, name, getattr(owner, name)) for owner, name, _ in patches]
    for owner, name, replacement in patches:
        setattr(owner, name, replacement)
    try:
        yield
    finally:
        for owner, name, original in saved:
            setattr(owner, name, original)


@contextlib.contextmanager
def answering_web_requests(answers: TapeAnswers) -> Iterator[None]:
    """Answer every HTTP request from the tape's web tape (#1364); without VCR.py, leave it to the refusals.

    A tape without a web tape is answered too, when VCR.py is installed: each
    request is then a Tape Miss named by its URL rather than by its socket.
    """
    from autoscout.web_tape import library_available
    from autoscout.web_tape import replaying_web_requests

    if not library_available():
        yield
        return
    tape = answers.tape
    with replaying_web_requests(
        tape.directory,
        tape.manifest,
        stage=lambda: answers.stage,
        miss=answers.web_miss,
        ended=lambda: answers.first_miss is not None,
        timed=answers.web_answer_reached,
    ):
        yield


# ── The adapters of a replay ──────────────────────────────────────────────


class _RecordedDate:
    """The clock of a replay: the date the night ran as."""

    def __init__(self, day: date) -> None:
        self._day = day

    def today(self) -> date:
        return self._day


def production_replay_adapters(root: Path) -> WeeklyWorkflowAdapters:
    """The adapters a weekly run builds for itself, over the replay's private checkout *root*.

    The code gate and the heartbeat printer are left out; :func:`replaying`
    then replaces what must not run in a replay.
    """
    from autoscout import weekly_workflow

    adapters = weekly_workflow.weekly_adapters(root)
    weekly_workflow.bind_weekly_stages(adapters)
    return adapters


def replaying(adapters: WeeklyWorkflowAdapters, answers: TapeAnswers, run_date: date) -> WeeklyWorkflowAdapters:
    """Make *adapters* replay: no lock, commit, push, code gate, Stage 0 probe, notice, presentation or tape."""
    from autoscout.weekly_workflow import _deterministic_stage_zero_codex_probe
    from autoscout.weekly_workflow import _deterministic_stage_zero_discovery_probe
    from autoscout.weekly_workflow import _NoOpPresentation
    from autoscout.weekly_workflow import _NoOpRepositoryAdapter

    adapters.repository = _NoOpRepositoryAdapter()
    adapters.clock = _RecordedDate(run_date)
    adapters.presentation = _NoOpPresentation(answers.enter_stage)
    adapters.code_gate = None
    adapters.stage_zero_codex_probe = _deterministic_stage_zero_codex_probe
    adapters.stage_zero_discovery_probe = _deterministic_stage_zero_discovery_probe
    adapters.run_tape_root = None
    return adapters


# ── Which nights replay whole ─────────────────────────────────────────────


@dataclass(frozen=True)
class TapedNightTask(NightTask):
    """A night replayed whole from the tape of its published start; plain data, like :class:`NightTask`.

    ``held.night`` names the published commit and the state commit the night
    started from; *adapters* builds the night's adapters over the private
    checkout (``None``: the production ones). A reason in ``evidence`` makes
    the night not replayable before anything runs.
    """

    tape: Path = Path()
    adapters: AdapterFactory | None = None


def taped_nights(repository: Path) -> dict[str, TapedNight]:
    """The taped nights under the repository's tape directory, by date."""
    try:
        nights = list_taped_nights(repository / TAPE_DIRECTORY)
    except OSError as exc:
        raise ReplayRefused(f"the Run Tapes under {TAPE_DIRECTORY} cannot be listed: {exc}") from exc
    return {night.night: night for night in nights}


def whole_night_start(night: TapedNight) -> tuple[TapedStart | None, str]:
    """The start a taped night is replayed from (its published one, complete), or why there is none."""
    start = night.published_start
    if start is None:
        return None, "no start of the night published a result to compare with"
    if not start.complete:
        return None, f"the Run Tape {start.directory.name} of the published start is incomplete"
    if start.partial:
        return None, f"the Run Tape {start.directory.name} of the published start taped only {start.partial}"
    return start, ""


def taped_listing(night: TapedNight) -> str:
    """How completely a taped night replays whole, for the listing."""
    start, reason = whole_night_start(night)
    starts = f"; {len(night.starts)} starts taped" if len(night.starts) > 1 else ""
    if start is None:
        return f"whole night: {Verdict.NOT_REPLAYABLE.value}: {reason}{starts}"
    held = ", ".join(_KIND_NAMES.get(kind, kind) for kind in start.kinds) or "nothing"
    published = f"published commit {start.published_commit[:12]}" if start.published_commit else "published"
    return f"whole night: from Run Tape {start.directory.name} ({start.kind} start, {published}; holds {held}{starts})"


def whole_night_task(
    repository: Path,
    run_dir: str,
    config: str,
    night: TapedNight,
    *,
    git_holds: bool,
    keep_workdir: bool = False,
    adapters: AdapterFactory | None = None,
) -> TapedNightTask | None:
    """The whole-night replay of a taped night, checked against what Git holds.

    ``None`` when the night's published start has no complete tape and Git
    holds the night (*git_holds*): its first half is replayed from Git
    instead. Without either, the night is not replayable, with the reason.
    """
    start, reason = whole_night_start(night)
    if start is not None:
        return taped_task(repository, run_dir, config, night, start, keep_workdir=keep_workdir, adapters=adapters)
    if git_holds:
        return None
    last = night.starts[-1]
    return TapedNightTask(
        repository,
        run_dir,
        config,
        HeldNight(NightCommit(run_date=night.night, commit="", parent=last.state_commit), starts=len(night.starts)),
        Evidence(reason=f"{reason}, and Git holds no night of the date to replay the first half of"),
        keep_workdir,
        tape=last.directory,
        adapters=adapters,
    )


def taped_task(
    repository: Path,
    run_dir: str,
    config: str,
    night: TapedNight,
    start: TapedStart,
    *,
    keep_workdir: bool = False,
    adapters: AdapterFactory | None = None,
) -> TapedNightTask:
    """The whole-night replay of *night* from the tape of *start*, checked against what Git holds."""
    published = start.published_commit or start.state_commit
    commit = NightCommit(run_date=start.operation_date or night.night, commit=published, parent=start.state_commit)
    reason = ""
    if not start.state_commit:
        reason = f"the Run Tape {start.directory.name} names no state commit"
    elif not night_replay._tree_exists(repository, f"{start.state_commit}^{{commit}}"):
        reason = f"Git holds no state commit {start.state_commit[:12]} of the Run Tape; fetch it"
    elif not night_replay._tree_exists(repository, f"{published}^{{commit}}"):
        reason = f"Git holds no published commit {published[:12]} of the night; fetch it"
    elif not night_replay._tree_exists(repository, f"{start.state_commit}:{config}"):
        reason = f"the state commit {start.state_commit[:12]} has no weekly config {config}"
    return TapedNightTask(
        repository,
        run_dir,
        config,
        HeldNight(commit, starts=len(night.starts)),
        Evidence(reason=reason),
        keep_workdir,
        tape=start.directory,
        adapters=adapters,
    )


# ── One taped night ───────────────────────────────────────────────────────


def _is_compared(relative: PurePosixPath) -> bool:
    """An artifact the comparison reads, or the night's workflow log, which says where a stage hit its budget."""
    if len(relative.parts) == 1:
        return relative.name in TAPED_ARTIFACTS or relative.name == WORKFLOW_LOG
    return relative.parts[0] == CANDIDATE_HISTORY_DIR


def materialize_taped(repository: Path, run_dir: str, config: str, night: NightCommit, workdir: Path) -> ReplayTree:
    """Lay out under *workdir* the state and configs at the state commit, and the night's published artifacts."""
    root = workdir / "checkout"
    replay_run_dir = root / run_dir
    night_files = workdir / "night"
    replay_run_dir.mkdir(parents=True)
    night_files.mkdir(parents=True)
    everything: Callable[[PurePosixPath], bool] = lambda path: True  # noqa: E731
    if night_replay._tree_exists(repository, f"{night.parent}:{run_dir}"):
        night_replay._extract(repository, f"{night.parent}:{run_dir}", [(everything, replay_run_dir)])
    if night_replay._tree_exists(repository, f"{night.commit}:{run_dir}"):
        night_replay._extract(repository, f"{night.commit}:{run_dir}", [(_is_compared, night_files)])
    for directory in dict.fromkeys((CONFIG_DIR, str(PurePosixPath(config).parent))):
        if directory not in {"", "."} and night_replay._tree_exists(repository, f"{night.parent}:{directory}"):
            night_replay._extract(repository, f"{night.parent}:{directory}", [(everything, root / directory)])
    live_config = root / config
    if not live_config.is_file():
        raise ReplayRefused(f"the state commit has no weekly config {config}")
    return ReplayTree(root=root, run_dir=replay_run_dir, live_config=live_config, night_files=night_files)


def own_directories(root: Path, workdir: Path) -> tuple[Path, ...]:
    """The closed list of the replay's own directories: its private checkout and the machine-local ones beside it.

    A saved result's files are put back only inside these (#1368), never in
    the night's published files of *workdir* nor anywhere on the machine.
    """
    return (root, *(workdir / directory for directory in _PRIVATE_DIRECTORIES.values()))


@contextlib.contextmanager
def _private_environment(root: Path, workdir: Path, recorded: Mapping[str, Any] | None = None) -> Iterator[None]:
    """Name the private checkout as the repository root, and move the machine-local directories into *workdir*.

    The variables of *recorded* (the manifest's ``replay_environment``, #1364)
    are set as the night had them, and one the night did not have is unset.
    """
    from autoscout.repository_root import REPOSITORY_ROOT_ENV

    values = {REPOSITORY_ROOT_ENV: str(root)}
    values.update({name: str(workdir / directory) for name, directory in _PRIVATE_DIRECTORIES.items()})
    night = {name: str(value) for name, value in (recorded or {}).items() if name in REPLAY_ENVIRONMENT}
    saved: dict[str, str | None] = {name: os.environ.get(name) for name in [*values, *night]}
    os.environ.update(values)
    for name, had in night.items():
        if had:
            os.environ[name] = had
        else:
            os.environ.pop(name, None)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _run_night(tree: ReplayTree, run_date: str, factory: AdapterFactory, answers: TapeAnswers, workdir: Path) -> Any:
    """Run the weekly workflow over *tree* as the night of *run_date*; its result, ``None`` after a Tape Miss."""
    from autoscout.weekly_workflow import run_weekly_workflow

    output = io.StringIO()
    recorded = answers.tape.manifest.get("replay_environment")
    environment = recorded if isinstance(recorded, Mapping) else None
    with (
        _private_environment(tree.root, workdir, environment),
        # A placeholder for each credential the night had, and none of this machine's (#1366).
        replay_credentials(night_credentials(answers.tape.manifest), workdir / "credentials"),
        night_replay._private_state_location(workdir) as database,
    ):
        try:
            store = night_replay._open_private_store(tree, database)
        except Exception as exc:
            raise ReplayRefused(
                f"the replay's private State Store could not be opened: {type(exc).__name__}: {exc}"
            ) from exc
        close = getattr(store, "close", None)
        if callable(close):
            close()
        try:
            with (
                refusing_outside_machine(answers),
                answering_web_requests(answers),
                answering_model_calls(answers),
                saved_results.answering_saved_results(answers, own_directories(tree.root, workdir)),
                # Time is the night's (#1369): the stages measure and wait on the replay's virtual clock.
                elapsed_time.installed(answers.clock),
                contextlib.redirect_stdout(output),
                contextlib.redirect_stderr(output),
            ):
                adapters = replaying(factory(tree.root), answers, date.fromisoformat(run_date))
                return run_weekly_workflow(
                    tree.live_config, tree.run_dir, tree.run_dir, adapters=adapters, monotonic=answers.clock.monotonic
                )
        except TapeMiss:
            return None
        except Exception as exc:
            if answers.first_miss is not None:
                return None
            raise ReplayRefused(
                f"the replay stopped with {type(exc).__name__}: {exc}\n{traceback.format_exc()}"
            ) from exc


def replay_taped_in(task: TapedNightTask, workdir: Path) -> NightReplay:
    """Replay the night of *task* whole in *workdir* and compare it with what the night published."""
    night = task.held.night

    def verdict(verdict: Verdict, **fields: Any) -> NightReplay:
        return NightReplay(
            run_date=night.run_date,
            night=night,
            verdict=verdict,
            starts=task.held.starts,
            tape=task.tape.name,
            **fields,
        )

    try:
        tape = open_tape(task.tape)
    except TapeRefused as exc:
        return verdict(Verdict.NOT_REPLAYABLE, reason=f"its Run Tape is refused: {exc}")
    if not tape.complete:
        return verdict(Verdict.NOT_REPLAYABLE, reason=f"the Run Tape {task.tape.name} is incomplete or damaged")
    from autoscout import web_tape

    if web_tape.web_tape_held(task.tape) and not web_tape.library_available():
        return verdict(
            Verdict.NOT_REPLAYABLE, reason=f"its web tape cannot be read: {web_tape.missing_library_reason()}"
        )
    tree = materialize_taped(task.repository, task.run_dir, task.config, night, workdir)
    # Inside the replay's environment: a path a pass takes from it is the replay's own, never this machine's (#1368).
    with _private_environment(tree.root, workdir):
        unsaved = saved_results_unreplayable(tape.manifest, tree, own_directories(tree.root, workdir))
    if unsaved:
        return verdict(Verdict.NOT_REPLAYABLE, reason=f"the Run Tape {task.tape.name} {unsaved}")
    answers = TapeAnswers(tape)
    result = _run_night(tree, night.run_date, task.adapters or production_replay_adapters, answers, workdir)
    miss = answers.first_miss
    if miss is not None and miss.unreplayable:
        return verdict(Verdict.NOT_REPLAYABLE, reason=f"the Run Tape {task.tape.name} {miss.describe()}")
    if miss is not None and budget_stop_not_reproduced(miss, answers, night_log(tree.night_files)):
        return verdict(Verdict.NOT_REPLAYABLE, reason=budget_stop_reason(miss))
    if miss is not None:
        return verdict(Verdict.TAPE_MISS, reason=miss.describe())
    differences = compare_taped(tree.night_files, tree.run_dir)
    recorded = str(tape.manifest.get("outcome") or "")
    replayed = str(getattr(getattr(result, "outcome", None), "value", ""))
    if recorded and replayed != recorded:
        differences = (f"outcome: night {recorded}; replay {replayed}", *differences)
    return verdict(
        Verdict.DIFFERS if differences else Verdict.IDENTICAL,
        books_compared=len(TAPED_ARTIFACTS),
        artifact_differences=differences,
    )


def saved_results_unreplayable(
    manifest: Mapping[str, Any], tree: ReplayTree, roots: Sequence[Path] | None = None
) -> str:
    """Why the saved results of a tape cannot replay the night of *tree*; empty when they can (#1367).

    Decided before the workflow runs: a pass the night's config has and the
    tape holds no saved result of (a tape recorded before saved results
    existed holds none), or a pass whose files lie outside the replay's own
    directories *roots* (default: its checkout). The machine inputs of #1368
    are decided when the replay asks for them.
    """
    missing = saved_results.missing_results(manifest, tree.live_config)
    if missing:
        named = ", ".join(f"{item.label} ({item.name})" for item in missing)
        return f"holds no saved result of {named}"
    own = tuple(roots) if roots is not None else (tree.root,)
    for item in saved_results.SAVED_INPUTS:
        if item.configured(tree.live_config) and saved_results.outside(item, tree.live_config, own):
            return f"cannot replay {item.label} ({item.name}): its files lie outside the replay's own directories"
    return ""


# ── A budget stop the replay could not reproduce (#1369) ─────────────────


def budget_stop_not_reproduced(miss: Miss, answers: TapeAnswers, entries: Sequence[Mapping[str, Any]]) -> bool:
    """Whether *miss* is a question the night did not ask only because its stage had run out of time.

    So it is when the night's log says the stage stopped at its time budget
    and the replay had already been given every answer the tape holds for
    the stage: the replay reached the point where the night stopped, and went
    on. A question asked while the stage still had answers left on the tape
    is a Tape Miss: the code asked something the night never asked.
    """
    if not (miss.new_request and answers.stage_answered(miss.stage)):
        return False
    return stopped_at_budget(entries, logged_in_stage(miss.stage, answers.tape.manifest.get(CHECKPOINTS_FIELD) or ()))


def budget_stop_reason(miss: Miss) -> str:
    """The reason a night whose budget stop in its stage was not reproduced is not replayable."""
    return (
        f"the night stopped stage {miss.stage} at its time budget, and the replay did not stop it at the same "
        f"point: it went on to ask {miss.question}"
    )


# ── The comparison ────────────────────────────────────────────────────────


def without_volatile_fields(name: str, content: bytes, volatile: frozenset[str]) -> bytes:
    """*content* of the artifact *name* without the fields of *volatile*; unchanged when none applies.

    A candidate or mention field is named as it is (``title``), a Candidate
    History field with ``history.`` before it, as the history replay names them.
    """
    if name in _CANDIDATE_RECORDS:
        fields = {field for field in volatile if not field.startswith(night_replay.HISTORY_PREFIX)}
    elif name == CANDIDATE_HISTORY_FILE:
        prefix = night_replay.HISTORY_PREFIX
        fields = {field[len(prefix) :] for field in volatile if field.startswith(prefix)}
    else:
        return content
    if not fields:
        return content
    try:
        records = json.loads(content)
    except ValueError:
        return content
    if not isinstance(records, list):
        return content
    kept = [
        {key: value for key, value in record.items() if key not in fields} if isinstance(record, dict) else record
        for record in records
    ]
    return json.dumps(kept, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")


def compare_taped(night_dir: Path, replay_dir: Path, volatile: Sequence[str] | None = None) -> tuple[str, ...]:
    """Each compared artifact that differs, with how; an artifact neither side has is no difference."""
    ignored = frozenset(night_replay.VOLATILE_FIELDS if volatile is None else volatile)
    result = compare_dirs(
        night_dir,
        replay_dir,
        TAPED_ARTIFACTS,
        stage="taped night",
        normalize=lambda name, content: without_volatile_fields(name, content, ignored),
    )
    return tuple(
        f"{entry.name}: {entry.detail}" for entry in result.entries if entry.status not in {"ok", "missing_both"}
    )


__all__ = [
    "TAPED_ARTIFACTS",
    "Miss",
    "TapeAnswers",
    "TapeMiss",
    "TapedNightTask",
    "answering_web_requests",
    "budget_stop_not_reproduced",
    "budget_stop_reason",
    "compare_taped",
    "materialize_taped",
    "model_question_summary",
    "own_directories",
    "production_replay_adapters",
    "refusing_outside_machine",
    "replay_taped_in",
    "replaying",
    "saved_results_unreplayable",
    "taped_listing",
    "taped_nights",
    "taped_task",
    "whole_night_start",
    "whole_night_task",
    "without_volatile_fields",
]

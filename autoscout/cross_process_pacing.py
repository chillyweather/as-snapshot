"""One pause per Host Policy entry across processes, the cap across processes, and the machine's role (#1391).

This is the Web Door's implementation (``autoscout/web_door.py``), as host
pacing is: only the door imports it, and the gate's stake
(``tests/test_web_door_stake.py``) fails any other module that does. Host
pacing (``autoscout/host_pacing.py``) keeps the pause among the collectors of
one process; this layer adds the processes of one machine, such as a weekly
run and a hand-started ``./scripts/collect-kirkus``. It covers hosts with a
Host Policy entry only: an unknown host and loopback stay paced in process
and create no file here.

**Files.** One directory per machine (``AUTOSCOUT_WEB_DOOR_DIR``, by default
``~/.local/state/autoscout/web-door/``, never inside the checkout; every
resolution of the default goes through :func:`default_directory`). For each
entry, named by its id:

- ``<id>.json``, the entry's state: the last request (on the wall clock, when
  it started or, once it ended, finished; the delay it declared; the process
  that sent it), the holder of the entry (its process and declared delay)
  and the cap's requests in their window (process and time). It is replaced
  whole, through a temporary file that is synced and then renamed, while
  ``<id>.lock`` is held: a process killed in the middle of a write, or a
  power loss, leaves the previous state, not half of one. A missing file is
  empty. A file that does not parse, has another format version, or holds a
  number that is not finite, is negative, or is out of bounds (a delay above a
  day) is read as empty and rewritten. Any other failure to read it (a
  symbolic link in its place, an error from the disk) is not read as empty:
  the entry's files are unusable (below), so a full cap is never forgotten.
- ``<id>.lock``: the kernel's ``flock``, held only to read and replace the
  state file, never during a wait.
- ``<id>.hold``: the kernel's ``flock``, held while the process has a request
  to the entry in flight or holds a lease on it (``WebDoor.lease``), so one
  process at a time sends to the entry. A process that dies releases it. A
  process that is stopped but alive (Ctrl-Z on a hand-started command) keeps
  it, and a caller without a deadline waits for it until it is resumed or
  ended.

Lock files are opened without following a symbolic link, as the pass lock
is (``autoscout/pass_lock.py``), and never removed: the lock is the kernel's,
never the file's existence. A lock belongs to its open file description, so
two opens in one process would block each other; each process opens an
entry's hold once and counts its holds (a lease and the requests inside it).
Host pacing already lets only one holder of an entry into this layer at a
time, so the count only nests.

**Pause.** A request or lease takes the entry's hold, waiting in slices of at
most ``HOST_POLL_SECONDS`` (host pacing's) of the caller's own *wait*. Then,
when the last request to the entry was another process's, it waits, as one
wait of the caller's *wait* (the way host pacing waits its pause, so a caller
that refuses a wait it cannot afford refuses it at once), until the largest
of the caller's declared delay, that request's declared delay and the entry's
``min_delay_seconds`` has passed since that request's recorded time. After
the process's own request it adds no wait: host pacing has already kept the
process's own pause. The door enters this layer after host pacing's claim and
pause and before host pacing records the request, so a *wait* that raises
here leaves nothing behind in either layer.

**Recording a request.** A request is recorded across processes when it
reaches the transport (``Hold.start``, once per transport call, under the
state lock, where the cap is spent): its start time, its declared delay and
this process. When it ends, its time is moved to its finish. A process killed
while the request is in flight (SIGKILL, or the default SIGTERM of a systemd
stop, which runs no ``finally``) leaves its start time, and the next process
waits the pause from it. A request that never reached the transport (a
*wait* that raised, an admission left without opening) records nothing.

**Handoff.** A lease with a request allowance keeps its bound across
processes: from the call, measured on the monotonic clock
(:func:`handoff_clock`), the hold must be had and the pause kept within the
allowance plus the larger of the lease's own delay and the declared delay of
the process holding the entry (or of the last request), or the door's
``HostHandoffError`` is raised, naming the host, before the body runs.

**Cap.** The process counts its own requests in process, in its committed
door, as the door always has; a second ``WebDoor`` in one process would not
see the first one's calls. This layer adds the requests other processes
recorded in the state file within the window, and records each of the
process's own transport calls there. The door checks the sum before pacing
and spends at each transport call, so a used-up cap is refused before any
connection.

**Clock.** Processes share the wall clock (:func:`clock`, the seam a test
replaces), not a monotonic reading that restarts at boot. Rule: a recorded
time later than now is read as now, and written back as now. So after the
clock is set back, a request recorded "in the future" makes a process wait at
most one pause, and a cap request recorded in the future stays counted for
one window from now, which never frees the cap sooner than its real window; a
clock set forward frees it at most by the jump.

**Unusable files** (a sandboxed agent session, a read-only home, a state file
that cannot be read) are found once per process and per entry, at its first
use, or at the first read or write that fails. An entry with a cap is then
refused (``WebDoorStateUnavailable`` in the door), because its cap cannot be
counted; an entry without a cap is paced in process only, as before #1391.
:func:`unusable_entries` names them with the reason, and
:func:`unusable_entry_codes` with a short code that holds no path, for the
door's counts (``web_door.request_counts``), which the weekly run writes to
its workflow log and run health reads.

**The machine's role** (:func:`machine_role`) and the file ``machine-role`` in
the directory: see there and :func:`note_scheduled_start`.

**Night Replay.** In a replay (``saved_results.replaying()``) the door skips
this layer: no file is read or written and no role is checked or recorded.
"""

from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import secrets
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from typing import Any

# The variable that moves the state directory; the suite points it at a temporary directory per test.
WEB_DOOR_DIR_ENV = "AUTOSCOUT_WEB_DOOR_DIR"
# The variable that states the machine's role for one command.
MACHINE_ROLE_ENV = "AUTOSCOUT_MACHINE_ROLE"
RUN_SERVER = "run-server"
DEVELOPMENT = "development"
MACHINE_ROLES = (RUN_SERVER, DEVELOPMENT)
MACHINE_ROLE_FILE = "machine-role"
# Exported by the scheduled wrapper on the run server for every scheduled job (``operator_notice.REPORT_RECORD_ENV``).
SCHEDULED_START_ENV = "AUTOSCOUT_REPORT_RECORD"

STATE_FORMAT_VERSION = 1
# A declared delay above a day is no delay; a state file holding one is read as empty.
MAX_DELAY_SECONDS = 86_400.0
# A wall-clock time beyond this (the year 2286) is no time.
MAX_TIME = 1e10
_FILE_MODE = 0o600
_DIRECTORY_MODE = 0o700
_MAX_STATE_BYTES = 1 << 20


def default_directory() -> Path:
    """The machine-local directory, beside the scheduled wrapper's logs in ``~/.local/state/autoscout/``.

    Every resolution of the default goes through here; the suite replaces it with a tripwire.
    """
    return Path.home() / ".local" / "state" / "autoscout" / "web-door"


def state_directory() -> Path:
    """The directory this process keeps the door's files in: ``AUTOSCOUT_WEB_DOOR_DIR``, or the default."""
    override = os.environ.get(WEB_DOOR_DIR_ENV, "").strip()
    return Path(override) if override else default_directory()


def clock() -> float:
    """The wall clock every process shares; a test replaces it on this module."""
    return time.time()


def handoff_clock() -> float:
    """The monotonic clock a lease's bounded handoff is measured on; a test replaces it on this module."""
    return time.monotonic()


# ── The machine's role ────────────────────────────────────────────────────


class MachineRoleError(ValueError):
    """``AUTOSCOUT_MACHINE_ROLE`` holds a value other than the two allowed; it never counts as the run server."""


def machine_role() -> str:
    """``run-server`` or ``development``; raises :class:`MachineRoleError` for an invalid variable. Writes nothing.

    In order:

    1. the variable ``AUTOSCOUT_MACHINE_ROLE``, ``run-server`` or ``development``;
    2. the file ``machine-role`` in the state directory, holding either word
       (any other content counts as no file);
    3. a scheduled start on the run server: the installed wrapper exports
       ``AUTOSCOUT_REPORT_RECORD`` for every scheduled job;
    4. otherwise ``development``.
    """
    stated = os.environ.get(MACHINE_ROLE_ENV)
    if stated is not None:
        if stated.strip() not in MACHINE_ROLES:
            raise MachineRoleError(f"{MACHINE_ROLE_ENV} is {stated!r}; it must be {RUN_SERVER!r} or {DEVELOPMENT!r}")
        return stated.strip()
    recorded = _recorded_role(state_directory())
    if recorded is not None:
        return recorded
    if _scheduled_start():
        return RUN_SERVER
    return DEVELOPMENT


def _scheduled_start() -> bool:
    return bool(os.environ.get(SCHEDULED_START_ENV, "").strip())


def _recorded_role(directory: Path) -> str | None:
    """The role the file ``machine-role`` records, or ``None`` when it is missing, unreadable or holds anything else."""
    try:
        descriptor = os.open(directory / MACHINE_ROLE_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            text = handle.read(256).decode("utf-8", "replace").strip()
    except OSError:
        return None
    return text if text in MACHINE_ROLES else None


_ROLE_NOTED: set[Path] = set()


def note_scheduled_start() -> None:
    """In a scheduled start whose role is the run server, record ``machine-role`` when it is missing.

    The door calls it at the first use of this layer for any entry in the
    process (so the nightly Kirkus pass records it too), never in a replay;
    later hand-started commands on the server then find the role. A file
    that already names a role, ``development`` included, is never
    overwritten (the variable still wins over it at step 1). A failure to
    write changes nothing else.
    """
    if not _scheduled_start():
        return
    directory = state_directory()
    with _REGISTRY_LOCK:
        if directory in _ROLE_NOTED:
            return
        _ROLE_NOTED.add(directory)
    try:
        role = machine_role()
    except MachineRoleError:
        return
    if role != RUN_SERVER or _recorded_role(directory) is not None:
        return
    try:
        _ensure_directory(directory)
        _replace(directory / MACHINE_ROLE_FILE, (RUN_SERVER + "\n").encode("utf-8"))
    except OSError:
        pass


# ── Files ─────────────────────────────────────────────────────────────────


def _ensure_directory(directory: Path) -> None:
    directory.mkdir(mode=_DIRECTORY_MODE, parents=True, exist_ok=True)


def _open_lock(path: Path) -> int:
    return os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, _FILE_MODE)


def _replace(path: Path, data: bytes) -> None:
    """Replace *path* whole: write a temporary file beside it, sync it, then rename it over *path*."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, _FILE_MODE)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


# ── The process ───────────────────────────────────────────────────────────

_PROCESS_LOCK = threading.Lock()
_PROCESS_TOKEN: tuple[int, str] | None = None


def process_token() -> str:
    """This process, as other processes see it: its id and a random part, so a reused process id is another."""
    global _PROCESS_TOKEN
    with _PROCESS_LOCK:
        pid = os.getpid()
        if _PROCESS_TOKEN is None or _PROCESS_TOKEN[0] != pid:
            _PROCESS_TOKEN = (pid, f"{pid}-{secrets.token_hex(6)}")
        return _PROCESS_TOKEN[1]


# ── State ─────────────────────────────────────────────────────────────────


@dataclass
class _State:
    """One entry's state file, read as empty when it is missing, corrupt, out of bounds or of another version."""

    # The last request's time: its start while it is in flight, its finish once it ended.
    last_finished: float | None = None
    last_delay_seconds: float = 0.0
    last_process: str | None = None
    holder_process: str | None = None
    holder_delay_seconds: float = 0.0
    # (process, time) of each transport call within the cap's window.
    cap: list[tuple[str, float]] = field(default_factory=list)

    @classmethod
    def parse(cls, data: bytes) -> _State:
        """The state *data* holds; empty on any failure to parse or any value out of bounds."""
        try:
            return cls._parse(data)
        except Exception:  # any failure to parse a state file reads as empty and never reaches a collector
            return cls()

    @classmethod
    def _parse(cls, data: bytes) -> _State:
        document = json.loads(data.decode("utf-8"))
        if not isinstance(document, dict) or document.get("format_version") != STATE_FORMAT_VERSION:
            return cls()
        last = document.get("last_request")
        holder = document.get("holder")
        state = cls()
        if last is not None:
            state.last_finished = _time(last["finished"])
            state.last_delay_seconds = _delay(last["delay_seconds"])
            state.last_process = _text(last["process"])
        if holder is not None:
            state.holder_process = _text(holder["process"])
            state.holder_delay_seconds = _delay(holder["delay_seconds"])
        cap = document.get("cap", [])
        if not isinstance(cap, list):
            raise ValueError("cap is not a list")
        state.cap = [(_text(process), _time(sent)) for process, sent in cap]
        return state

    def dump(self, entry_id: str) -> bytes:
        document: dict[str, Any] = {
            "format_version": STATE_FORMAT_VERSION,
            "entry": entry_id,
            "last_request": None
            if self.last_finished is None
            else {
                "finished": self.last_finished,
                "delay_seconds": self.last_delay_seconds,
                "process": self.last_process,
            },
            "holder": None
            if self.holder_process is None
            else {"process": self.holder_process, "delay_seconds": self.holder_delay_seconds},
            "cap": [[process, sent] for process, sent in self.cap],
        }
        return (json.dumps(document, sort_keys=True) + "\n").encode("utf-8")


def _number(value: Any, upper: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError("not a number")
    number = float(value)
    if not math.isfinite(number) or number < 0 or number > upper:
        raise ValueError("out of bounds")
    return number


def _time(value: Any) -> float:
    return _number(value, MAX_TIME)


def _delay(value: Any) -> float:
    return _number(value, MAX_DELAY_SECONDS)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("not text")
    return value


class StateUnavailable(OSError):
    """The door's state directory or an entry's files cannot be created, read or written."""


@dataclass(frozen=True)
class Entry:
    """One Host Policy entry's files in one directory."""

    directory: Path
    entry_id: str

    @property
    def state_path(self) -> Path:
        return self.directory / f"{self.entry_id}.json"

    @property
    def state_lock_path(self) -> Path:
        return self.directory / f"{self.entry_id}.lock"

    @property
    def hold_path(self) -> Path:
        return self.directory / f"{self.entry_id}.hold"


# Per process and per (directory, entry): why the files are unusable (absent when usable), the short code
# of why, whether they were checked, a thread lock for the state lock, the hold.
_UNUSABLE: dict[Entry, str] = {}
_UNUSABLE_CODES: dict[Entry, str] = {}
_CHECKED: set[Entry] = set()
_STATE_LOCKS: dict[Entry, threading.Lock] = {}
_HOLDS: dict[Entry, list[int]] = {}  # [descriptor, count]
_REGISTRY_LOCK = threading.Lock()


def entry(entry_id: str) -> Entry:
    """The files of *entry_id* in this process's state directory."""
    return Entry(state_directory(), entry_id)


def _state_lock(target: Entry) -> threading.Lock:
    with _REGISTRY_LOCK:
        return _STATE_LOCKS.setdefault(target, threading.Lock())


@contextmanager
def _locked_state(target: Entry) -> Iterator[_State]:
    """Hold the entry's state lock and yield its state; what the body leaves in the state is written back.

    The kernel lock is held only here, never during a wait. Raises
    :class:`StateUnavailable` when the files cannot be used.
    """
    with _state_lock(target):
        try:
            _ensure_directory(target.directory)
            descriptor = _open_lock(target.state_lock_path)
        except OSError as exc:
            raise StateUnavailable(str(exc)) from exc
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            raw = _read_bytes(target.state_path)
            state = _State.parse(raw)
            yield state
            after = state.dump(target.entry_id)
            if after != raw:  # a missing, corrupt or older file is rewritten too
                _replace(target.state_path, after)
        except StateUnavailable:
            raise
        except OSError as exc:
            raise StateUnavailable(str(exc)) from exc
        finally:
            os.close(descriptor)


def _read_bytes(path: Path) -> bytes:
    """The state file's bytes; empty when it is missing. Any other failure raises :class:`StateUnavailable`.

    A symbolic link in its place is not followed, and is a failure.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return b""
    except OSError as exc:
        raise StateUnavailable(f"the state file {path.name} cannot be opened: {exc}") from exc
    try:
        with os.fdopen(descriptor, "rb") as handle:
            return handle.read(_MAX_STATE_BYTES)
    except OSError as exc:
        raise StateUnavailable(f"the state file {path.name} cannot be read: {exc}") from exc


def usable(target: Entry) -> bool:
    """Whether the entry's files can be used; checked once per process at the first use, then remembered."""
    with _REGISTRY_LOCK:
        if target in _CHECKED:
            return target not in _UNUSABLE
    reason: str | None = None
    code = UNKNOWN_FAILURE
    try:
        with _locked_state(target):
            pass
        os.close(_open_lock(target.hold_path))
    except OSError as exc:
        reason, code = str(exc) or type(exc).__name__, failure_code(exc)
    with _REGISTRY_LOCK:
        if target not in _CHECKED:
            _CHECKED.add(target)
            if reason is not None:
                _UNUSABLE[target] = reason
                _UNUSABLE_CODES[target] = code
        return target not in _UNUSABLE


def mark_unusable(target: Entry, failure: OSError) -> None:
    """Record that a read or write failed: the entry is paced in process (or refused, with a cap) from now on."""
    with _REGISTRY_LOCK:
        _CHECKED.add(target)
        if target not in _UNUSABLE:
            _UNUSABLE[target] = str(failure) or "the state files failed"
            _UNUSABLE_CODES[target] = failure_code(failure)


# The code of a failure that carries no error number.
UNKNOWN_FAILURE = "unknown"


def failure_code(failure: BaseException) -> str:
    """The short code of why the files failed: the error number's name (``EACCES``, ``EROFS``), or ``unknown``.

    Never the failure's text, which can hold a path. A :class:`StateUnavailable`
    raised from an ``OSError`` carries that error's number in its cause.
    """
    seen: BaseException | None = failure
    while seen is not None:
        number = getattr(seen, "errno", None)
        if isinstance(number, int) and number in errno.errorcode:
            return errno.errorcode[number]
        seen = seen.__cause__
    return UNKNOWN_FAILURE


def unusable_entries() -> dict[str, str]:
    """The entries whose files this process found unusable, by entry id, with the reason; read-only.

    An entry without a cap among them is paced in process only; one with a
    cap is refused by the door. The text can hold a path; :func:`unusable_entry_codes` holds none.
    """
    with _REGISTRY_LOCK:
        return {
            target.entry_id: reason for target, reason in sorted(_UNUSABLE.items(), key=lambda item: item[0].entry_id)
        }


def unusable_entry_codes() -> dict[str, str]:
    """:func:`unusable_entries` with each reason's short code (:func:`failure_code`) instead of its text; read-only."""
    with _REGISTRY_LOCK:
        return {
            target.entry_id: code for target, code in sorted(_UNUSABLE_CODES.items(), key=lambda item: item[0].entry_id)
        }


# ── The hold ──────────────────────────────────────────────────────────────


def _take_hold(target: Entry) -> bool:
    """Take the entry's hold for this process without waiting; ``True`` when it is now held."""
    with _REGISTRY_LOCK:
        held = _HOLDS.get(target)
        if held is not None:
            held[1] += 1
            return True
    try:
        descriptor = _open_lock(target.hold_path)
    except OSError as exc:
        raise StateUnavailable(str(exc)) from exc
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return False
    except OSError as exc:
        os.close(descriptor)
        raise StateUnavailable(str(exc)) from exc
    with _REGISTRY_LOCK:
        held = _HOLDS.get(target)
        if held is not None:  # another thread of this process took it meanwhile; nest in its hold
            held[1] += 1
            os.close(descriptor)
        else:
            _HOLDS[target] = [descriptor, 1]
    return True


def _drop_hold(target: Entry) -> None:
    with _REGISTRY_LOCK:
        held = _HOLDS[target]
        held[1] -= 1
        if held[1]:
            return
        del _HOLDS[target]
    os.close(held[0])


def _holds_once(target: Entry) -> bool:
    with _REGISTRY_LOCK:
        held = _HOLDS.get(target)
        return held is not None and held[1] == 1


@dataclass(frozen=True)
class Handoff:
    """A lease's bound: from *started* (on :func:`handoff_clock`), one request allowance plus the larger declared delay.

    *refusal* builds the exception a handoff that cannot be kept raises (the
    door's ``HostHandoffError``, naming the host).
    """

    started: float
    request_allowance_seconds: float
    delay_seconds: float
    refusal: Callable[[], BaseException]

    def remaining(self, other_delay_seconds: float) -> float:
        bound = self.request_allowance_seconds + max(self.delay_seconds, other_delay_seconds)
        return self.started + bound - handoff_clock()

    def refused(self) -> BaseException:
        return self.refusal()


def _read_now(recorded: float, now: float) -> float:
    """The clock rule: a time recorded later than now is read as now."""
    return min(recorded, now)


class HoldEnded(RuntimeError):
    """A transport call on a hold that has ended: the entry is no longer this process's, so nothing is recorded."""


class Hold:
    """This process's hold on an entry, for one admitted request or a lease."""

    def __init__(self, target: Entry, delay_seconds: float) -> None:
        self.target = target
        self.delay_seconds = float(delay_seconds)
        # Whether a transport call of this hold was recorded; then its end moves the record to the finish.
        self.reached = False
        # Set at the hold's exit, under the state lock; ``start`` refuses after it.
        self.ended = False
        # Set by each ``start``: the wall-clock seconds since another process's request to the entry, when the
        # state file named another process's request as the last one; ``None`` otherwise (the Web Door's counts).
        self.after_another_process: float | None = None

    def start(self, cap: tuple[float, int, int] | None = None) -> bool:
        """Record one transport call starting now; with *cap* (window, limit, own count), spend it first.

        Returns ``False``, recording nothing, when the cap is used up. Raises
        :class:`HoldEnded` on a hold that has ended, recording nothing, and
        :class:`StateUnavailable`. Sets :attr:`after_another_process`, by the clock rule.
        """
        me = process_token()
        with _locked_state(self.target) as state:
            if self.ended:
                raise HoldEnded(f"the hold on {self.target.entry_id} has ended")
            now = clock()
            last, last_process = state.last_finished, state.last_process
            self.after_another_process = None if last is None or last_process == me else now - _read_now(last, now)
            if cap is not None:
                window_seconds, limit, own_in_window = cap
                _prune(state, window_seconds, now)
                others = sum(1 for process, _sent in state.cap if process != me)
                if own_in_window + others >= limit:
                    return False
                state.cap.append((me, now))
            state.last_finished, state.last_delay_seconds, state.last_process = now, self.delay_seconds, me
        self.reached = True
        return True


@contextmanager
def held(
    target: Entry,
    delay_seconds: float,
    floor_seconds: float,
    wait: Callable[[float], None],
    handoff: Handoff | None = None,
    *,
    poll_seconds: float,
) -> Iterator[Hold]:
    """Hold the entry across processes for one request or a lease, after the pause another process asks.

    Yields the :class:`Hold`, whose ``start`` records each transport call; on
    exit a recorded request's time moves to its finish. A wait for another
    process's hold is a series of waits of at most *poll_seconds* (the door
    passes ``HOST_POLL_SECONDS``). Raises :class:`StateUnavailable` when the
    files cannot be used (the caller decides what that means) and the
    handoff's refusal when a bounded handoff cannot be kept.
    """
    me = process_token()
    while not _take_hold(target):
        if handoff is None:
            wait(poll_seconds)
            continue
        with _locked_state(target) as state:
            other_delay = state.holder_delay_seconds
        remaining = handoff.remaining(other_delay)
        if remaining <= 0:
            raise handoff.refused()
        wait(min(poll_seconds, remaining))
    hold = Hold(target, delay_seconds)
    try:
        with _locked_state(target) as state:
            now = clock()
            if state.holder_process != me:
                state.holder_process, state.holder_delay_seconds = me, float(delay_seconds)
            if state.last_finished is not None and state.last_finished > now:
                state.last_finished = now  # the clock rule, written back
            last_finished, last_delay, last_process = state.last_finished, state.last_delay_seconds, state.last_process
        if last_finished is not None and last_process != me:
            pause = max(float(delay_seconds), last_delay, floor_seconds)
            remaining = last_finished + pause - now
            if remaining > 0:
                if handoff is not None and remaining > handoff.remaining(max(last_delay, floor_seconds)):
                    raise handoff.refused()
                wait(remaining)
        yield hold
    finally:
        try:
            with _locked_state(target) as state:
                hold.ended = True
                # This process held the entry for the whole request, so its finish is the entry's last
                # request whatever the record says now.
                if hold.reached:
                    state.last_finished = clock()
                    state.last_delay_seconds = hold.delay_seconds
                    state.last_process = me
                if _holds_once(target) and state.holder_process == me:
                    state.holder_process, state.holder_delay_seconds = None, 0.0
        except StateUnavailable as exc:
            mark_unusable(target, exc)
        finally:
            hold.ended = True
            _drop_hold(target)


# ── The cap ───────────────────────────────────────────────────────────────


def others_in_window(target: Entry, window_seconds: float) -> int:
    """How many transport calls other processes recorded within the window; raises :class:`StateUnavailable`."""
    me = process_token()
    with _locked_state(target) as state:
        _prune(state, window_seconds, clock())
        return sum(1 for process, _sent in state.cap if process != me)


def _prune(state: _State, window_seconds: float, now: float) -> None:
    """Drop the calls older than the window; a call recorded later than now is read, and kept, as now."""
    read = [(process, _read_now(sent, now)) for process, sent in state.cap]
    state.cap = [(process, sent) for process, sent in read if sent > now - window_seconds]


def reset() -> None:
    """Forget this process's decisions and holds; the suite starts each test from it. Files stay."""
    with _REGISTRY_LOCK:
        _UNUSABLE.clear()
        _UNUSABLE_CODES.clear()
        _CHECKED.clear()
        _STATE_LOCKS.clear()
        _ROLE_NOTED.clear()
        holds = list(_HOLDS.values())
        _HOLDS.clear()
    for descriptor, _count in holds:
        try:
            os.close(descriptor)
        except OSError:
            pass


__all__ = [
    "DEVELOPMENT",
    "MACHINE_ROLES",
    "MACHINE_ROLE_ENV",
    "MACHINE_ROLE_FILE",
    "MAX_DELAY_SECONDS",
    "RUN_SERVER",
    "SCHEDULED_START_ENV",
    "STATE_FORMAT_VERSION",
    "UNKNOWN_FAILURE",
    "WEB_DOOR_DIR_ENV",
    "Entry",
    "Handoff",
    "Hold",
    "HoldEnded",
    "MachineRoleError",
    "StateUnavailable",
    "clock",
    "default_directory",
    "entry",
    "failure_code",
    "handoff_clock",
    "held",
    "machine_role",
    "mark_unusable",
    "note_scheduled_start",
    "others_in_window",
    "process_token",
    "reset",
    "state_directory",
    "unusable_entries",
    "unusable_entry_codes",
    "usable",
]

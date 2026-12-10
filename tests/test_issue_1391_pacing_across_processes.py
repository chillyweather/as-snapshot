"""The Web Door keeps a Host Policy entry's pause, lease and cap across processes, and run-server-only entries (#1391).

The tests that need two processes start real children (``tests/web_door_child.py``)
that share the test's Web Door directory and send to a fake transport that
records wall-clock start and finish times; no child connects anywhere, and
each ends itself after a minute whatever the test does. A child that must
overlap the test's own request writes a file once it has started and waits
for the test's go. Gaps are asserted as lower bounds only. The checks that a
wait was asked at all need a child, or the test, to act within the pause it
overlaps (0.5 to 2 s), so an extremely loaded machine could fail them. Every
wait in the test process goes through a ``_Waits`` that fails the test past a
generous total instead of hanging. The rest run in
the test process with fake transports and fake clocks.
"""

from __future__ import annotations

import itertools
import json
import os
import pickle
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
from collections.abc import Iterator
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.request import Request

import pytest

from autoscout import cross_process_pacing
from autoscout import host_pacing
from autoscout import operator_notice
from autoscout import saved_results
from autoscout import web_door
from autoscout.host_policy import parse_policy
from autoscout.web_door import FOLLOW_REDIRECTS
from autoscout.web_door import CapUsedUp
from autoscout.web_door import HostHandoffError
from autoscout.web_door import RunServerOnlyRefused
from autoscout.web_door import WebDoor
from autoscout.web_door import WebDoorRefusal
from autoscout.web_door import WebDoorStateUnavailable

CHILD = Path(__file__).with_name("web_door_child.py")
REPOSITORY = Path(__file__).resolve().parents[1]
WRAPPER = REPOSITORY / "deploy" / "server" / "autoscout-scheduled-run"
DELAY = 0.3
HOST = "paced.example.test"
URL = f"https://{HOST}/page-"
# No test waits longer than this in total; a wait past it fails the test instead of hanging.
WAIT_BOUND_SECONDS = 20.0


def _document(*, delay: float = DELAY, cap: int | None = None, run_server_only: bool = False) -> dict[str, Any]:
    paced: dict[str, Any] = {
        "id": "paced",
        "hosts": [HOST],
        "access": "allowed",
        "min_delay_seconds": delay,
        "basis": "a test entry",
    }
    if cap is not None:
        paced["cap"] = {"requests": cap, "window_seconds": 600}
    if run_server_only:
        paced["run_server_only"] = True
    return {"format_version": 1, "entries": [paced]}


def _door(**kwargs: Any) -> WebDoor:
    return WebDoor(parse_policy(_document(**kwargs)))


def _until(condition: Any, what: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"{what} did not happen within {timeout:g} s"
        time.sleep(0.01)


class _Waits(list[float]):
    """A caller's wait: records each wait and sleeps it, and fails the test once the total passes the bound."""

    def __init__(self, *, sleep: bool = True) -> None:
        super().__init__()
        self._sleep = sleep

    def __call__(self, seconds: float) -> None:
        self.append(seconds)
        if sum(self) > WAIT_BOUND_SECONDS:
            raise AssertionError(f"the door asked for more than {WAIT_BOUND_SECONDS:g} s of waits: {list(self)}")
        if self._sleep:
            time.sleep(seconds)


class _Deadline(Exception):
    """A caller's wait that refuses: its deadline."""


def _refusing(waits: list[float]) -> Any:
    def refuse(seconds: float) -> None:
        waits.append(seconds)
        raise _Deadline(seconds)

    return refuse


class _Child:
    """One child process sending through the door, with its record file."""

    def __init__(self, tmp_path: Path, name: str, *, go: bool = False, **arguments: Any) -> None:
        self.record = tmp_path / f"{name}.jsonl"
        self.ready = tmp_path / f"{name}.ready"
        self.started = tmp_path / f"{name}.started"
        self.go_file = tmp_path / f"{name}.go"
        arguments.setdefault("policy", _document())
        arguments.setdefault("url", URL)
        arguments.update(record=str(self.record), ready=str(self.ready))
        if go:
            arguments.update(started=str(self.started), go=str(self.go_file))
        self.process = subprocess.Popen(
            [sys.executable, str(CHILD), json.dumps(arguments)],
            cwd=REPOSITORY,
            env=dict(os.environ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def _alive_until(self, path: Path, what: str) -> None:
        def there() -> bool:
            if path.exists():
                return True
            if self.process.poll() is not None:
                raise AssertionError(f"the child ended before it {what}: {self.process.communicate()}")
            return False

        _until(there, f"the child {what}")

    def wait_started(self) -> None:
        self._alive_until(self.started, "started")

    def go(self) -> None:
        self.go_file.write_text("go", encoding="utf-8")

    def wait_ready(self) -> None:
        self._alive_until(self.ready, "became ready")

    def finish(self, timeout: float = 60.0) -> None:
        _stdout, stderr = self.process.communicate(timeout=timeout)
        assert self.process.returncode == 0, stderr.decode("utf-8", "replace")

    def kill(self, sent: signal.Signals = signal.SIGKILL) -> None:
        self.process.send_signal(sent)
        self.process.communicate(timeout=30)

    def records(self) -> list[dict[str, Any]]:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]

    def requests(self) -> list[dict[str, Any]]:
        return [record for record in self.records() if "finish" in record]

    def waits(self) -> list[float]:
        return [record["wait"] for record in self.records() if "wait" in record]


@pytest.fixture
def children() -> Iterator[list[_Child]]:
    started: list[_Child] = []
    yield started
    for child in started:
        if child.process.poll() is None:
            child.kill()


class _Response:
    def read(self) -> bytes:
        return b"ok"

    def close(self) -> None:
        pass


class _Recorder:
    """A fake transport in the test process: records wall-clock start and finish of each request."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        start = time.time()
        self.sent.append({"url": request.full_url, "start": start, "finish": time.time()})
        return _Response()


def _unreachable(request: Request, timeout: float, handlers: Any = ()) -> Any:
    raise AssertionError(f"the transport was reached for {request.full_url}")


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    fake = _Recorder()
    monkeypatch.setattr(web_door, "transport", fake)
    return fake


def _files() -> list[str]:
    """The files in the test's Web Door directory."""
    directory = cross_process_pacing.state_directory()
    return sorted(path.name for path in directory.iterdir()) if directory.is_dir() else []


def _state(entry_id: str = "paced") -> dict[str, Any]:
    return json.loads((cross_process_pacing.state_directory() / f"{entry_id}.json").read_text(encoding="utf-8"))


def _write_state(document: dict[str, Any] | str, entry_id: str = "paced") -> Path:
    directory = cross_process_pacing.state_directory()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{entry_id}.json"
    path.write_text(document if isinstance(document, str) else json.dumps(document), encoding="utf-8")
    return path


def _gaps_hold(requests: list[dict[str, Any]], delay: float) -> None:
    ordered = sorted(requests, key=lambda request: request["start"])
    for previous, following in itertools.pairwise(ordered):
        assert following["start"] - previous["finish"] >= delay, (previous, following)


# ── Two processes keep one pause ──────────────────────────────────────────


def test_two_real_processes_sending_to_one_entry_keep_its_delay_between_their_requests(
    tmp_path: Path, children: list[_Child]
) -> None:
    for name in ("first", "second"):
        children.append(_Child(tmp_path, name, go=True, mode="send", requests=3, work_seconds=0.05))
    for child in children:
        child.wait_started()
    for child in children:
        child.go()
    for child in children:
        child.finish()

    requests = children[0].requests() + children[1].requests()
    assert len(requests) == 6
    assert len({request["pid"] for request in requests}) == 2
    _gaps_hold(requests, DELAY)
    assert any(wait > 0 for child in children for wait in child.waits())


def test_a_declared_delay_larger_than_the_tables_is_kept_after_another_process(
    tmp_path: Path, children: list[_Child], recorder: _Recorder
) -> None:
    after = _Child(tmp_path, "after", go=True, mode="send", requests=1)
    children.append(after)
    after.wait_started()
    _door().send(Request(f"{URL}parent"), owner=object(), wait=_Waits(), timeout=5, delay_seconds=0.6)
    after.go()
    after.finish()

    (request,) = after.requests()
    # The child declared nothing; the parent's declared 0.6 s is the larger delay, and the child waited for it.
    assert after.waits() and request["start"] - recorder.sent[0]["finish"] >= 0.6


# ── A dead process blocks nothing, and leaves its pause ───────────────────


def test_a_process_killed_while_holding_a_lease_does_not_block_the_next_one(
    tmp_path: Path, children: list[_Child], recorder: _Recorder
) -> None:
    pause = 1.0
    holder = _Child(tmp_path, "holder", mode="lease", requests=1, delay=pause, policy=_document(delay=pause))
    children.append(holder)
    holder.wait_ready()
    door = _door(delay=pause)
    refused: list[float] = []

    # While the lease is held, another process's request waits for it, in slices of the poll.
    with pytest.raises(_Deadline):
        door.send(Request(f"{URL}blocked"), owner=object(), wait=_refusing(refused), timeout=5)
    assert refused == [host_pacing.HOST_POLL_SECONDS] and recorder.sent == []

    holder.kill()
    waits = _Waits()
    door.send(Request(f"{URL}after"), owner=object(), wait=waits, timeout=5)

    (held,) = holder.requests()
    assert len(recorder.sent) == 1
    # The pause after the dead run's request is the cross-process layer's: nothing of the refused attempt counts.
    assert waits and recorder.sent[0]["start"] - held["finish"] >= pause


@pytest.mark.parametrize("sent", [signal.SIGKILL, signal.SIGTERM], ids=["SIGKILL", "SIGTERM"])
def test_a_process_killed_while_its_request_is_in_flight_leaves_the_pause_from_its_start(
    sent: signal.Signals, tmp_path: Path, children: list[_Child], recorder: _Recorder
) -> None:
    pause = 1.0
    flying = _Child(tmp_path, "flying", mode="hang-in-transport", policy=_document(delay=pause))
    children.append(flying)
    flying.wait_ready()
    flying.kill(sent)
    waits = _Waits()

    _door(delay=pause).send(Request(f"{URL}after"), owner=object(), wait=waits, timeout=5)

    (in_flight,) = [record for record in flying.records() if record.get("in_flight")]
    assert waits and recorder.sent[0]["start"] - in_flight["start"] >= pause


def test_an_admission_left_without_opening_records_no_request(recorder: _Recorder) -> None:
    with _door().admit(f"{URL}a", owner=object(), wait=_Waits()):
        pass

    assert _state()["last_request"] is None and recorder.sent == []


def test_each_redirect_hop_is_recorded_as_the_entrys_last_request_when_it_starts(
    shared_clock: _SharedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = shared_clock.now
    seen: list[float] = []

    def redirecting_once(request: Request, timeout: float, handlers: Any = ()) -> Any:
        if request.full_url == f"{URL}a":
            shared_clock.now += 5
            raise _redirect(request.full_url, f"{URL}moved")
        seen.append(_state()["last_request"]["finished"])
        return _Response()

    monkeypatch.setattr(web_door, "transport", redirecting_once)

    _door(delay=0).send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5, redirects=FOLLOW_REDIRECTS)

    # While the hop is in flight the record is the hop's start, not the first call's.
    assert seen == [first + 5]


@pytest.mark.parametrize("location", [f"{URL}moved", "https://unpaced.example.test/moved"])
def test_a_hop_after_the_admit_block_ended_is_not_sent_or_recorded_and_the_other_process_keeps_its_pause(
    shared_clock: _SharedClock, monkeypatch: pytest.MonkeyPatch, location: str
) -> None:
    calls: list[str] = []
    in_flight, release = threading.Event(), threading.Event()

    def slow_redirect(request: Request, timeout: float, handlers: Any = ()) -> Any:
        calls.append(request.full_url)
        if request.full_url == f"{URL}a":
            in_flight.set()
            assert release.wait(30)
            raise _redirect(request.full_url, location)
        return _Response()

    monkeypatch.setattr(web_door, "transport", slow_redirect)
    door = _door(delay=2)
    raised: list[BaseException] = []

    def worker(admission: web_door.Admission) -> None:
        try:
            admission.open(Request(f"{URL}a"), timeout=5, redirects=FOLLOW_REDIRECTS)
        except BaseException as exc:  # the worker's outcome is the assertion
            raised.append(exc)

    with door.admit(f"{URL}a", owner=object(), wait=_Waits()) as admission:
        thread = threading.Thread(target=worker, args=(admission,))
        thread.start()
        assert in_flight.wait(30)
    # The caller gave up the request; another process then takes the entry and finishes a request at +6.
    other_finish = shared_clock.now + 6
    shared_clock.now = other_finish
    _another_process_sent_at(other_finish)
    release.set()
    thread.join(30)

    assert calls == [f"{URL}a"]
    assert len(raised) == 1 and isinstance(raised[0], web_door.WebDoorUsageError)
    assert _state()["last_request"] == {"finished": other_finish, "delay_seconds": 0.0, "process": "another-process"}
    shared_clock.now = other_finish + 0.5
    asked: list[float] = []
    door.send(Request(f"{URL}b"), owner=object(), wait=asked.append, timeout=5)
    assert asked == [1.5]


def test_an_ended_hold_refuses_to_start_and_records_nothing(shared_clock: _SharedClock) -> None:
    with _door(delay=0).admit(f"{URL}a", owner=object(), wait=_Waits()) as admission:
        hold = admission.hold
    _another_process_sent_at(shared_clock.now)
    shared_clock.now += 1

    assert hold is not None
    with pytest.raises(cross_process_pacing.HoldEnded):
        hold.start()
    assert _state()["last_request"]["process"] == "another-process"


def test_a_request_that_ends_records_its_finish_as_this_processs_last_request_whatever_the_record_says(
    shared_clock: _SharedClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def overwritten(request: Request, timeout: float, handlers: Any = ()) -> Any:
        _another_process_sent_at(shared_clock.now)  # a foreign record while this process holds the entry
        shared_clock.now += 3
        return _Response()

    monkeypatch.setattr(web_door, "transport", overwritten)

    _door(delay=0).send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5, delay_seconds=4)

    last = _state()["last_request"]
    assert last == {
        "finished": shared_clock.now,
        "delay_seconds": 4.0,
        "process": cross_process_pacing.process_token(),
    }


# ── A request never sent delays nobody ────────────────────────────────────


class _SharedClock:
    """One fake clock for host pacing, the wall clock and the handoff clock; a wait moves it."""

    def __init__(self) -> None:
        self.now = 2_000_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def shared_clock(monkeypatch: pytest.MonkeyPatch) -> _SharedClock:
    fake = _SharedClock()
    for name in ("clock", "handoff_clock"):
        monkeypatch.setattr(cross_process_pacing, name, fake)
    monkeypatch.setattr(host_pacing, "clock", fake)
    return fake


def _another_process_sent_at(when: float, delay: float = 0.0) -> None:
    _write_state(
        {
            "format_version": 1,
            "entry": "paced",
            "last_request": {"finished": when, "delay_seconds": delay, "process": "another-process"},
            "holder": None,
            "cap": [],
        }
    )


def test_a_cross_process_wait_that_raises_leaves_no_pause_in_this_process(
    shared_clock: _SharedClock, recorder: _Recorder
) -> None:
    door = _door(delay=10)
    sent_at = shared_clock.now
    _another_process_sent_at(sent_at)
    shared_clock.now = sent_at + 1
    refused: list[float] = []

    with pytest.raises(_Deadline):
        door.send(Request(f"{URL}a"), owner=object(), wait=_refusing(refused), timeout=5)
    shared_clock.now = sent_at + 4
    asked: list[float] = []

    def moving(seconds: float) -> None:
        asked.append(seconds)
        shared_clock.now += seconds

    door.send(Request(f"{URL}b"), owner=object(), wait=moving, timeout=5)

    assert refused == [9.0]
    # Exactly the rest of the other process's pause; the attempt never sent counts for nothing.
    assert asked == [6.0] and len(recorder.sent) == 1


@pytest.mark.parametrize("mode", ["hang-in-wait", "raise-in-wait"])
def test_a_wait_whose_request_was_never_sent_delays_other_processes_by_at_most_one_pause(
    mode: str, tmp_path: Path, children: list[_Child], recorder: _Recorder
) -> None:
    pause = 2.0
    policy = _document(delay=pause)
    # The second process declares a long delay, so its pause after the first request is long.
    abandoned = _Child(tmp_path, "abandoned", go=True, mode=mode, delay=30, policy=policy)
    third = _Child(tmp_path, "third", go=True, mode="send", requests=1, policy=policy)
    children.extend([abandoned, third])
    abandoned.wait_started()
    third.wait_started()
    _door(delay=pause).send(Request(f"{URL}first"), owner=object(), wait=_Waits(), timeout=5)
    abandoned.go()
    if mode == "hang-in-wait":
        abandoned.wait_ready()
        abandoned.kill()
    else:
        abandoned.finish()
        assert next(record["refused_wait"] for record in abandoned.records()) > pause
    third.go()
    third.finish()

    assert abandoned.requests() == []
    waits = third.waits()
    # The third process waits the rest of the entry's pause after the first request, never the 30 s nobody sent.
    assert waits and sum(waits) <= pause
    (request,) = third.requests()
    assert request["start"] - recorder.sent[0]["finish"] >= pause


# ── The lease across processes ────────────────────────────────────────────


def test_a_lease_waiting_on_another_process_keeps_its_bounded_handoff_in_poll_slices_and_fails_by_name(
    tmp_path: Path, children: list[_Child], recorder: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_pacing, "HOST_POLL_SECONDS", 0.1)
    holder = _Child(tmp_path, "holder", mode="lease", delay=0.6, policy=_document(delay=0.1))
    children.append(holder)
    holder.wait_ready()
    door = _door(delay=0.1)
    ran: list[str] = []
    waits = _Waits()
    started = time.monotonic()

    with pytest.raises(HostHandoffError) as refused:
        with door.lease(f"{URL}run", 0.1, owner=object(), wait=waits, request_allowance_seconds=0.2):
            ran.append("body")

    assert ran == [] and recorder.sent == []
    assert HOST in str(refused.value)
    assert len(waits) >= 3 and max(waits) <= 0.1
    # The bound is the allowance plus the larger declared delay, the holder's 0.6 s: 0.8 s, counted from the call.
    assert time.monotonic() - started >= 0.75


def test_a_bounded_handoff_is_measured_on_the_monotonic_clock_whatever_the_wall_clock_does(
    tmp_path: Path, children: list[_Child], recorder: _Recorder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(host_pacing, "HOST_POLL_SECONDS", 0.1)
    holder = _Child(tmp_path, "holder", mode="lease", delay=0.1, policy=_document(delay=0.1))
    children.append(holder)
    holder.wait_ready()
    wall = _SharedClock()
    monkeypatch.setattr(cross_process_pacing, "clock", wall)
    waits = _Waits()

    def stepping_back(seconds: float) -> None:
        wall.now -= 100  # the wall clock is set back during every wait
        waits(seconds)

    with pytest.raises(HostHandoffError):
        with _door(delay=0.1).lease(
            f"{URL}run", 0.1, owner=object(), wait=stepping_back, request_allowance_seconds=0.2
        ):
            pass

    assert sum(waits) < 2


def test_a_lease_waits_for_a_live_process_and_starts_once_it_lets_the_entry_go(
    tmp_path: Path, children: list[_Child], recorder: _Recorder
) -> None:
    holder = _Child(tmp_path, "holder", mode="lease", hold_seconds=0.5, delay=0.1, policy=_document(delay=0.1))
    children.append(holder)
    holder.wait_ready()
    waits = _Waits()
    run = object()

    with _door(delay=0.1).lease(f"{URL}run", 0.1, owner=run, wait=waits, request_allowance_seconds=5):
        began = time.time()
    holder.finish()

    (released,) = [record["released"] for record in holder.records() if "released" in record]
    assert waits and began >= released


def test_a_lease_that_ends_without_a_request_records_none(
    tmp_path: Path, children: list[_Child], recorder: _Recorder
) -> None:
    holder = _Child(tmp_path, "holder", mode="lease", hold_seconds=0.05, delay=5)
    children.append(holder)
    holder.finish()
    waits = _Waits(sleep=False)

    _door().send(Request(f"{URL}a"), owner=object(), wait=waits, timeout=5, delay_seconds=5)

    assert waits == [] and len(recorder.sent) == 1


# ── The cap across processes ──────────────────────────────────────────────


def test_a_cap_used_up_by_another_process_is_refused_by_name_before_any_wait_or_connection(
    tmp_path: Path, children: list[_Child], monkeypatch: pytest.MonkeyPatch
) -> None:
    capped = _document(delay=1.0, cap=2)
    spender = _Child(tmp_path, "spender", mode="send", requests=2, policy=capped)
    children.append(spender)
    spender.finish()
    assert len(spender.requests()) == 2
    monkeypatch.setattr(web_door, "transport", _unreachable)
    waits = _Waits(sleep=False)

    with pytest.raises(CapUsedUp) as used_up:
        WebDoor(parse_policy(capped)).send(Request(f"{URL}third"), owner=object(), wait=waits, timeout=5)

    assert (used_up.value.entry_id, used_up.value.reason_code) == ("paced", "cap_used_up")
    # The entry's 1 s pause after the other process's request would have been asked for: the cap came first.
    assert waits == []


def _redirect(url: str, location: str) -> urllib.error.HTTPError:
    headers = Message()
    headers["Location"] = location
    return urllib.error.HTTPError(url, 302, "Found", headers, BytesIO(b""))


def test_each_transport_call_spends_the_cap_across_processes_a_hop_included(
    tmp_path: Path, children: list[_Child], monkeypatch: pytest.MonkeyPatch
) -> None:
    capped = _document(delay=0, cap=2)
    spender = _Child(tmp_path, "spender", mode="send", requests=1, policy=capped)
    children.append(spender)
    spender.finish()
    calls: list[str] = []

    def redirecting(request: Request, timeout: float, handlers: Any = ()) -> Any:
        calls.append(request.full_url)
        raise _redirect(request.full_url, f"{URL}moved")

    monkeypatch.setattr(web_door, "transport", redirecting)

    with pytest.raises(CapUsedUp):
        WebDoor(parse_policy(capped)).send(
            Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5, redirects=FOLLOW_REDIRECTS
        )

    # The first call is the cap's second request; the hop would be its third, and is never sent.
    assert calls == [f"{URL}a"]


def test_a_cap_spent_partly_by_another_process_leaves_only_the_rest(
    tmp_path: Path, children: list[_Child], recorder: _Recorder
) -> None:
    capped = _document(delay=0, cap=3)
    spender = _Child(tmp_path, "spender", mode="send", requests=2, policy=capped)
    children.append(spender)
    spender.finish()
    door = WebDoor(parse_policy(capped))

    door.send(Request(f"{URL}mine"), owner=object(), wait=_Waits(), timeout=5)
    with pytest.raises(CapUsedUp):
        door.send(Request(f"{URL}over"), owner=object(), wait=_Waits(), timeout=5)

    assert [request["url"] for request in recorder.sent] == [f"{URL}mine"]


# ── The clock rule ────────────────────────────────────────────────────────


def test_a_request_recorded_in_the_future_waits_one_pause_and_is_written_back_as_now(
    shared_clock: _SharedClock, recorder: _Recorder
) -> None:
    door = _door(delay=1)
    _another_process_sent_at(shared_clock.now + 86_400, delay=5)
    refused: list[float] = []

    with pytest.raises(_Deadline):
        door.send(Request(f"{URL}a"), owner=object(), wait=_refusing(refused), timeout=5)
    assert refused == [5.0]
    assert _state()["last_request"]["finished"] == shared_clock.now
    shared_clock.now += 3
    asked: list[float] = []
    door.send(Request(f"{URL}b"), owner=object(), wait=asked.append, timeout=5)

    assert asked == [2.0]


def test_a_cap_request_recorded_in_the_future_stays_counted_one_window_and_no_longer(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder
) -> None:
    wall = _SharedClock()
    monkeypatch.setattr(cross_process_pacing, "clock", wall)
    future = [["another", wall.now + 86_400]]
    _write_state({"format_version": 1, "entry": "paced", "last_request": None, "holder": None, "cap": future})
    door = _door(delay=0, cap=1)

    with pytest.raises(CapUsedUp):
        door.send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5)
    wall.now += 600
    door.send(Request(f"{URL}b"), owner=object(), wait=_Waits(), timeout=5)

    assert len(recorder.sent) == 1


# ── Run-server-only entries and the machine's role ────────────────────────


@pytest.fixture
def no_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite's role taken away: the machine's role is found as on a machine nobody configured."""
    monkeypatch.delenv(cross_process_pacing.MACHINE_ROLE_ENV, raising=False)
    monkeypatch.delenv(operator_notice.REPORT_RECORD_ENV, raising=False)


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A scheduled start, as the installed wrapper makes it."""
    monkeypatch.setenv(operator_notice.REPORT_RECORD_ENV, str(tmp_path / "reports" / "job.json"))


def _role_file() -> Path:
    return cross_process_pacing.state_directory() / cross_process_pacing.MACHINE_ROLE_FILE


def _write_role(text: str) -> None:
    _role_file().parent.mkdir(parents=True, exist_ok=True)
    _role_file().write_text(text, encoding="utf-8")


def _send_run_server_only(url: str = f"{URL}a") -> None:
    _door(run_server_only=True).send(Request(url), owner=object(), wait=_Waits(), timeout=5)


def test_a_run_server_only_entry_is_refused_on_a_development_machine_before_any_pause_or_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")
    monkeypatch.setattr(web_door, "transport", _unreachable)
    waits = _Waits(sleep=False)
    door = _door(run_server_only=True)

    with pytest.raises(RunServerOnlyRefused) as refused:
        door.send(Request(f"{URL}a"), owner=object(), wait=waits, timeout=5)
    with pytest.raises(RunServerOnlyRefused):
        with door.lease(f"{URL}a", 1, owner=object(), wait=waits):
            pass

    assert isinstance(refused.value, urllib.error.URLError)
    assert (refused.value.entry_id, refused.value.reason_code) == ("paced", "run_server_only")
    described = refused.value.describe()
    assert "'paced'" in described and "only the run server" in described
    assert "if this machine is the run server, set AUTOSCOUT_MACHINE_ROLE=run-server" in described
    assert waits == [] and _files() == []


def test_the_committed_amazon_and_pw_entries_are_refused_on_a_development_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")
    monkeypatch.setattr(web_door, "transport", _unreachable)

    for url, entry_id in (
        ("https://www.amazon.com/gp/bestsellers/books", "amazon"),
        ("https://reader.publishersweekly.com/publishers_weekly/20261201/index.html", "pw-reader"),
    ):
        with pytest.raises(RunServerOnlyRefused) as refused:
            web_door.send(Request(url), owner=object(), wait=_Waits(), timeout=5)
        assert refused.value.entry_id == entry_id


def test_a_run_server_only_entry_is_allowed_on_the_run_server(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "run-server")

    _send_run_server_only()

    assert len(recorder.sent) == 1


def test_an_invalid_role_variable_never_counts_as_the_run_server_and_names_the_two_values(
    monkeypatch: pytest.MonkeyPatch, scheduled: None
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "server")
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(RunServerOnlyRefused) as refused:
        _send_run_server_only()

    assert "'run-server'" in str(refused.value) and "'development'" in str(refused.value)


@pytest.mark.usefixtures("no_role")
def test_the_role_file_in_the_state_directory_marks_the_run_server(recorder: _Recorder) -> None:
    _write_role("run-server\n")

    _send_run_server_only()

    assert len(recorder.sent) == 1


@pytest.mark.usefixtures("no_role", "scheduled")
def test_a_role_file_that_says_development_is_respected_and_never_overwritten_by_a_scheduled_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)
    _write_role("development\n")

    with pytest.raises(RunServerOnlyRefused):
        _send_run_server_only()
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "run-server")
    monkeypatch.setattr(web_door, "transport", _Recorder())
    _send_run_server_only(f"{URL}b")  # the variable still wins over the file

    assert _role_file().read_text(encoding="utf-8") == "development\n"


@pytest.mark.usefixtures("no_role")
def test_a_role_file_with_other_content_counts_as_no_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)
    _write_role("the run server, probably\n")

    with pytest.raises(RunServerOnlyRefused) as refused:
        _send_run_server_only()

    assert "this machine is development" in str(refused.value)


@pytest.mark.usefixtures("no_role", "scheduled")
def test_a_scheduled_start_with_an_old_wrapper_is_the_run_server_and_records_the_role(recorder: _Recorder) -> None:
    _write_role("not a role\n")

    _send_run_server_only()

    assert len(recorder.sent) == 1
    assert _role_file().read_text(encoding="utf-8") == "run-server\n"


@pytest.mark.usefixtures("scheduled")
def test_a_scheduled_start_with_the_new_wrapper_records_the_role_at_the_first_use_of_any_entry(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "run-server")

    # An ordinary entry, as the nightly Kirkus pass sends to.
    _door().send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5)
    monkeypatch.delenv(cross_process_pacing.MACHINE_ROLE_ENV)
    monkeypatch.delenv(operator_notice.REPORT_RECORD_ENV)

    assert cross_process_pacing.machine_role() == "run-server"


@pytest.mark.usefixtures("scheduled")
def test_a_scheduled_start_stated_as_development_records_no_role(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")

    _door().send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5)

    assert not _role_file().exists()


@pytest.mark.usefixtures("no_role")
def test_a_machine_nobody_configured_is_a_development_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(RunServerOnlyRefused) as refused:
        _send_run_server_only()

    assert "this machine is development" in str(refused.value)
    assert not _role_file().exists()


def test_the_installed_wrapper_exports_the_scheduled_start_variable_and_the_role() -> None:
    text = WRAPPER.read_text(encoding="utf-8")

    assert re.search(rf"\bexport {re.escape(cross_process_pacing.SCHEDULED_START_ENV)}=", text)
    assert cross_process_pacing.SCHEDULED_START_ENV == operator_notice.REPORT_RECORD_ENV
    assert re.search(
        rf"^export {cross_process_pacing.MACHINE_ROLE_ENV}={cross_process_pacing.RUN_SERVER}$", text, re.MULTILINE
    )


def test_loopback_and_unknown_hosts_are_unaffected_by_the_role_and_create_no_files(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")
    door = _door(run_server_only=True)

    for url in ("https://unknown.example.test/a", "https://unknown.example.test/b", "http://127.0.0.1:8080/x"):
        door.send(Request(url), owner=object(), wait=_Waits(), timeout=5)
    with door.lease("https://unknown.example.test/", 0, owner=object(), wait=_Waits()):
        pass

    assert len(recorder.sent) == 3
    assert _files() == []


# ── The state directory ───────────────────────────────────────────────────


def test_the_suite_keeps_the_web_door_directory_in_a_temporary_directory_of_the_tests_own(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    resolved = cross_process_pacing.state_directory().resolve()

    assert resolved.is_relative_to(tmp_path_factory.getbasetemp().resolve())


def test_a_child_refuses_to_start_without_its_own_web_door_directory(tmp_path: Path) -> None:
    environment = {name: value for name, value in os.environ.items() if name != cross_process_pacing.WEB_DOOR_DIR_ENV}
    arguments = {"policy": _document(), "url": URL, "mode": "send", "record": str(tmp_path / "r"), "ready": "x"}

    finished = subprocess.run(
        [sys.executable, str(CHILD), json.dumps(arguments)], env=environment, capture_output=True, timeout=60
    )

    assert finished.returncode == 3 and not (tmp_path / "r").exists()


@pytest.mark.parametrize(
    "content",
    [
        "not json {",
        '{"format_version": 99, "last_request": {"finished": "x"}}',
        '{"format_version": 1, "cap": 7}',
        '{"format_version": 1, "last_request": {"finished": 1' + "0" * 400 + ', "delay_seconds": 1, "process": "p"}}',
        '{"format_version": 1, "cap": ' + "[" * 100_000 + "]" * 100_000 + "}",
        '{"format_version": 1, "last_request": {"finished": 1, "delay_seconds": Infinity, "process": "p"}}',
        '{"format_version": 1, "last_request": {"finished": 1, "delay_seconds": 86401, "process": "p"}}',
        '{"format_version": 1, "last_request": {"finished": -5, "delay_seconds": 1, "process": "p"}}',
    ],
    ids=[
        "not-json",
        "other-version",
        "cap-not-a-list",
        "huge-integer",
        "deep-nesting",
        "infinity",
        "delay-over-a-day",
        "negative",
    ],
)
def test_a_corrupt_foreign_or_out_of_bounds_state_file_is_read_as_empty_and_rewritten(
    content: str, recorder: _Recorder
) -> None:
    _write_state(content)
    waits = _Waits(sleep=False)

    _door(cap=5).send(Request(f"{URL}a"), owner=object(), wait=waits, timeout=5)

    assert waits == [] and len(recorder.sent) == 1
    rewritten = _state()
    assert rewritten["format_version"] == cross_process_pacing.STATE_FORMAT_VERSION
    assert len(rewritten["cap"]) == 1


def test_the_state_files_are_private(recorder: _Recorder) -> None:
    _door().send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5)

    directory = cross_process_pacing.state_directory()
    names = _files()
    assert names == ["paced.hold", "paced.json", "paced.lock"]
    assert all((directory / name).stat().st_mode & 0o077 == 0 for name in names)


@pytest.fixture
def unusable_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A state directory below a plain file: it can never be created, as in a sandbox or a read-only home."""
    blocker = tmp_path / "a-file"
    blocker.write_text("", encoding="utf-8")
    directory = blocker / "web-door"
    monkeypatch.setenv(cross_process_pacing.WEB_DOOR_DIR_ENV, str(directory))
    return directory


@pytest.mark.usefixtures("unusable_directory")
def test_an_unusable_directory_refuses_a_capped_entry_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)
    waits = _Waits(sleep=False)

    with pytest.raises(WebDoorStateUnavailable) as refused:
        _door(cap=4).send(Request(f"{URL}a"), owner=object(), wait=waits, timeout=5)

    assert (refused.value.entry_id, refused.value.reason_code) == ("paced", "web_door_state_unavailable")
    assert isinstance(refused.value, WebDoorRefusal) and waits == []
    restored = pickle.loads(pickle.dumps(refused.value))
    assert type(restored) is WebDoorStateUnavailable and restored.describe() == refused.value.describe()


@pytest.mark.usefixtures("unusable_directory")
def test_an_unusable_directory_leaves_an_uncapped_entry_paced_in_process_and_says_so(
    recorder: _Recorder, pacing_clock: Any
) -> None:
    from tests.pacing_clock import Pauses

    door = _door(delay=7)
    pauses = Pauses()

    door.send(Request(f"{URL}a"), owner=object(), wait=pauses.append, timeout=5)
    door.send(Request(f"{URL}b"), owner=object(), wait=pauses.append, timeout=5)

    assert list(pauses) == [7.0] and len(recorder.sent) == 2
    assert list(web_door.entries_with_unusable_files()) == ["paced"]


def _state_file_replaced_by_a_link(tmp_path: Path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"format_version": 1, "cap": [["another", time.time()]] * 9}), encoding="utf-8")
    directory = cross_process_pacing.state_directory()
    (directory / "paced.json").unlink()
    (directory / "paced.json").symlink_to(target)


def _state_file_replaced_by_a_directory(tmp_path: Path) -> None:
    path = cross_process_pacing.state_directory() / "paced.json"
    path.unlink()
    path.mkdir()


@pytest.mark.parametrize("breaking", [_state_file_replaced_by_a_link, _state_file_replaced_by_a_directory])
def test_a_state_file_that_cannot_be_read_after_first_use_refuses_a_capped_entry_by_name(
    breaking: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recorder: _Recorder
) -> None:
    door = _door(delay=0, cap=9)
    door.send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5)
    breaking(tmp_path)
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(WebDoorStateUnavailable):
        door.send(Request(f"{URL}b"), owner=object(), wait=_Waits(), timeout=5)

    assert len(recorder.sent) == 1
    assert list(web_door.entries_with_unusable_files()) == ["paced"]


@pytest.mark.parametrize("breaking", [_state_file_replaced_by_a_link, _state_file_replaced_by_a_directory])
def test_a_state_file_that_cannot_be_read_after_first_use_leaves_an_uncapped_entry_paced_in_process(
    breaking: Any, tmp_path: Path, recorder: _Recorder
) -> None:
    door = _door(delay=0)
    door.send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5)
    breaking(tmp_path)

    door.send(Request(f"{URL}b"), owner=object(), wait=_Waits(), timeout=5)
    door.send(Request(f"{URL}c"), owner=object(), wait=_Waits(), timeout=5)

    assert len(recorder.sent) == 3
    assert list(web_door.entries_with_unusable_files()) == ["paced"]


def test_a_run_server_only_refusal_is_picklable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")
    with pytest.raises(RunServerOnlyRefused) as refused:
        _send_run_server_only()

    restored = pickle.loads(pickle.dumps(refused.value))

    assert type(restored) is RunServerOnlyRefused and restored.describe() == refused.value.describe()


# ── Night Replay ──────────────────────────────────────────────────────────


class _Responder:
    def answer_saved_result(self, saved_input: Any) -> dict[str, Any]:
        raise AssertionError("no saved result is asked for")

    def miss(self, question: str) -> BaseException:
        return AssertionError(question)

    def unreplayable(self, reason: str) -> BaseException:
        return AssertionError(reason)


@pytest.mark.usefixtures("scheduled")
def test_in_a_replay_nothing_is_read_or_written_and_no_role_is_checked_or_recorded(
    monkeypatch: pytest.MonkeyPatch, recorder: _Recorder, tmp_path: Path
) -> None:
    # A scheduled start on the run server from the first send: outside a replay this records the role file.
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "run-server")
    door = _door(cap=3, run_server_only=True)

    with saved_results.answering_saved_results(_Responder(), tmp_path / "replay"):
        door.send(Request(f"{URL}a"), owner=object(), wait=_Waits(), timeout=5)
        with door.lease(f"{URL}b", 0, owner=object(), wait=_Waits(), request_allowance_seconds=1):
            pass
        monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")
        door.send(Request(f"{URL}c"), owner=object(), wait=_Waits(), timeout=5)

    assert len(recorder.sent) == 2
    assert _files() == []

"""The Web Door counts requests and smallest gaps per Host Policy entry; the run logs them and run health reads them (#1391).

Every test runs in this process with a fake transport, so nothing connects.
The door's clocks are fakes the caller's wait moves: host pacing's clock and,
where a test needs it, the wall clock the files across processes use.
"""

from __future__ import annotations

import io
import json
import threading
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any
from typing import cast
from urllib.request import Request

import pytest
from test_issue_1181_russian_edition_nightly import _run_weekly

from autoscout import cross_process_pacing
from autoscout import host_pacing
from autoscout import saved_results
from autoscout import web_door
from autoscout.host_policy import committed_policy
from autoscout.host_policy import parse_policy
from autoscout.run_health import run_health
from autoscout.russian_edition_settings import SWITCH
from autoscout.russian_workflow import render_workflow_result
from autoscout.web_door import FOLLOW_REDIRECTS
from autoscout.web_door import WebDoor
from autoscout.web_door_health import STAGE_NAME
from autoscout.web_door_health import WALL_CLOCK_TOLERANCE_SECONDS
from autoscout.web_door_health import health_lines
from autoscout.web_door_health import log_detail
from autoscout.weekly_workflow import WeeklyWorkflow
from autoscout.weekly_workflow import deterministic_adapters

DELAY = 3.0
PACED = "https://paced.example.test/page"
OTHER = "https://other.example.test/page"
OPEN_LIBRARY = "https://openlibrary.org/search.json?q="


def _policy() -> Any:
    return parse_policy(
        {
            "format_version": 1,
            "entries": [
                {
                    "id": "paced",
                    "hosts": ["paced.example.test"],
                    "access": "allowed",
                    "min_delay_seconds": DELAY,
                    "basis": "a test entry",
                },
                {
                    "id": "capped",
                    "hosts": ["capped.example.test"],
                    "access": "allowed",
                    "min_delay_seconds": 0,
                    "cap": {"requests": 5, "window_seconds": 600},
                    "basis": "a test entry with a cap",
                },
            ],
        }
    )


class _Clock:
    """Host pacing's clock and, apart, the wall clock; the caller's wait moves both."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.wall = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now

    def wall_clock(self) -> float:
        return self.wall

    def wait(self, seconds: float) -> None:
        assert 0 <= seconds < 3600, f"an unbounded wait: {seconds}"
        self.pass_time(seconds)

    def pass_time(self, seconds: float) -> None:
        self.now += seconds
        self.wall += seconds


class _Response(io.BytesIO):
    def __init__(self, url: str) -> None:
        super().__init__(b"ok")
        self.url = url


def _redirect(url: str, location: str) -> urllib.error.HTTPError:
    headers = Message()
    headers["Location"] = location
    return urllib.error.HTTPError(url, 302, "Found", headers, io.BytesIO(b""))


class _Transport:
    """Answers every request; redirects a URL ending in ``-hop`` once, fails one ending in ``-fail``, and records
    each call's URL and time."""

    def __init__(self, clock: _Clock) -> None:
        self.clock = clock
        self.calls: list[tuple[str, float]] = []

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        self.calls.append((request.full_url, self.clock.now))
        if request.full_url.endswith("-fail"):
            raise urllib.error.URLError("the fake host failed")
        if request.full_url.endswith("-hop"):
            raise _redirect(request.full_url, request.full_url[: -len("-hop")] + "-landed")
        return _Response(request.full_url)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(host_pacing, "clock", fake)
    monkeypatch.setattr(cross_process_pacing, "clock", fake.wall_clock)
    return fake


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> _Transport:
    fake = _Transport(clock)
    monkeypatch.setattr(web_door, "transport", fake)
    return fake


def _send(door: WebDoor, url: str, clock: _Clock, **keys: Any) -> None:
    door.send(Request(url), owner=object(), wait=clock.wait, timeout=5, **keys).close()


# ── The door's counts ─────────────────────────────────────────────────────


def test_requests_count_every_transport_call_redirect_hops_included(clock: _Clock, transport: _Transport) -> None:
    door = WebDoor(_policy())

    _send(door, f"{PACED}-hop", clock, redirects=FOLLOW_REDIRECTS)
    _send(door, f"{PACED}-b", clock)

    assert len(transport.calls) == 3
    assert door.request_counts()["paced"]["requests"] == 3


def test_the_gap_runs_from_the_end_of_one_request_to_the_first_transport_call_of_the_next(
    clock: _Clock, transport: _Transport
) -> None:
    door = WebDoor(_policy())

    with door.admit(f"{PACED}-a", owner="run", wait=clock.wait) as admission:
        admission.open(Request(f"{PACED}-a"), timeout=5).close()
        clock.pass_time(5.0)  # reading the body: the request ends with the block
    with door.admit(f"{PACED}-b", owner="run", wait=clock.wait) as admission:
        clock.pass_time(1.0)  # the caller prepares the request after the pause
        admission.open(Request(f"{PACED}-b"), timeout=5).close()

    counts = door.request_counts()["paced"]
    # From the end of the first (not its start, 9 s before) to the first call of the next (not its admission, 3 s).
    assert counts["smallest_gap_seconds"] == DELAY + 1.0
    assert counts["smallest_gap_in_process_seconds"] == DELAY + 1.0
    assert counts["smallest_gap_after_another_process_seconds"] is None


def test_the_gap_before_a_redirect_hop_is_counted(clock: _Clock, transport: _Transport) -> None:
    door = WebDoor(_policy())

    _send(door, f"{PACED}-a", clock)
    # The hop waits the entry's pause after its request's redirect answer (#1421), and its gap is counted.
    _send(door, f"{PACED}-hop", clock, redirects=FOLLOW_REDIRECTS)

    assert [time for _url, time in transport.calls] == [1000.0, 1000.0 + DELAY, 1000.0 + 2 * DELAY]
    assert door.request_counts()["paced"]["smallest_gap_seconds"] == DELAY


@pytest.mark.parametrize("pauses", [(10.0, 4.0, 10.0), (4.0, 10.0, 10.0)])
def test_the_smallest_of_unequal_gaps_is_kept(clock: _Clock, transport: _Transport, pauses: tuple[float, ...]) -> None:
    door = WebDoor(_policy())

    _send(door, f"{PACED}-a", clock)
    for index, pause in enumerate(pauses):
        clock.pass_time(pause)
        _send(door, f"{PACED}-{index}", clock)

    counts = door.request_counts()["paced"]
    assert counts["smallest_gap_in_process_seconds"] == 4.0
    assert counts["smallest_gap_seconds"] == 4.0


@pytest.mark.parametrize(
    ("other_delay", "then_pause", "after_another", "in_process"),
    [
        (4.0, 10.0, 4.0, 10.0),  # the gap after the other process's request is the smaller
        (8.0, 0.0, 8.0, DELAY),  # the gap within this process is the smaller
    ],
)
def test_the_smallest_gap_is_the_smaller_of_the_in_process_and_the_cross_process_one(
    clock: _Clock,
    transport: _Transport,
    other_delay: float,
    then_pause: float,
    after_another: float,
    in_process: float,
) -> None:
    door = WebDoor(_policy())
    _another_process_sent("paced", clock.wall, delay=other_delay)

    _send(door, f"{PACED}-a", clock)
    clock.pass_time(then_pause)
    _send(door, f"{PACED}-b", clock)

    counts = door.request_counts()["paced"]
    assert counts["smallest_gap_after_another_process_seconds"] == after_another
    assert counts["smallest_gap_in_process_seconds"] == in_process
    assert counts["smallest_gap_seconds"] == min(after_another, in_process)


def test_a_request_whose_transport_raises_still_ends_and_the_next_gap_is_measured(
    clock: _Clock, transport: _Transport
) -> None:
    door = WebDoor(_policy())

    with pytest.raises(urllib.error.URLError):
        _send(door, f"{PACED}-fail", clock)
    _send(door, f"{PACED}-b", clock)

    counts = door.request_counts()["paced"]
    assert counts["requests"] == 2
    assert counts["smallest_gap_in_process_seconds"] == DELAY


def test_a_worker_whose_first_call_is_counted_after_its_admit_block_ended_leaves_nothing_in_flight(
    clock: _Clock, transport: _Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    door = WebDoor(_policy())
    started, ended = threading.Event(), threading.Event()
    racing = {"on": True}
    original = door._start

    def start_then_let_the_block_end(target: Any, hold: Any) -> Any:
        result = original(target, hold)
        if racing["on"]:
            started.set()
            assert ended.wait(10), "the admit block did not end"
        return result

    monkeypatch.setattr(door, "_start", start_then_let_the_block_end)
    failures: list[BaseException] = []

    def worker(admission: Any) -> None:
        try:
            admission.open(Request(f"{PACED}-a"), timeout=5).close()
        except BaseException as exc:  # reported by the test thread
            failures.append(exc)

    with door.admit(f"{PACED}-a", owner="run", wait=clock.wait) as admission:
        thread = threading.Thread(target=worker, args=(admission,))
        thread.start()
        assert started.wait(10), "the worker did not reach the transport"
    # The block has ended; only now is the worker's first call counted.
    ended.set()
    thread.join(10)
    assert not thread.is_alive() and failures == []
    racing["on"] = False

    clock.pass_time(5.0)
    _send(door, f"{PACED}-b", clock)

    assert door.request_counts()["paced"]["smallest_gap_in_process_seconds"] == 5.0


def _another_process_sent(entry_id: str, finished: float, delay: float = 0.0) -> None:
    """Write the entry's state file as another process leaves it after its request."""
    directory = cross_process_pacing.state_directory()
    directory.mkdir(parents=True, exist_ok=True)
    state = {
        "format_version": cross_process_pacing.STATE_FORMAT_VERSION,
        "entry": entry_id,
        "last_request": {"finished": finished, "delay_seconds": delay, "process": "4242-another"},
        "holder": None,
        "cap": [],
    }
    (directory / f"{entry_id}.json").write_text(json.dumps(state), encoding="utf-8")


def test_the_first_gap_after_another_processs_request_is_measured_from_its_record_on_the_wall_clock(
    clock: _Clock, transport: _Transport
) -> None:
    door = WebDoor(_policy())
    _another_process_sent("paced", clock.wall - 1.0)

    _send(door, f"{PACED}-a", clock)
    _send(door, f"{PACED}-b", clock)

    counts = door.request_counts()["paced"]
    # The first request waited the rest of the pause after the other process's request (on the wall clock).
    assert counts["smallest_gap_after_another_process_seconds"] == DELAY
    assert counts["smallest_gap_in_process_seconds"] == DELAY
    assert counts["requests"] == 2


def test_another_processs_request_between_two_of_this_processs_is_the_gap_measured(
    clock: _Clock, transport: _Transport
) -> None:
    door = WebDoor(_policy())
    _send(door, f"{PACED}-a", clock)
    clock.pass_time(10.0)
    # Another process sent after this one, 2 s ago, declaring a delay of 4 s.
    _another_process_sent("paced", clock.wall - 2.0, delay=4.0)

    _send(door, f"{PACED}-b", clock)

    counts = door.request_counts()["paced"]
    assert counts["smallest_gap_after_another_process_seconds"] == 4.0
    assert counts["smallest_gap_in_process_seconds"] is None


def test_fewer_than_two_requests_give_no_gap(clock: _Clock, transport: _Transport) -> None:
    door = WebDoor(_policy())

    _send(door, f"{PACED}-a", clock)

    counts = door.request_counts()["paced"]
    assert counts["requests"] == 1
    assert counts["smallest_gap_seconds"] is None
    assert counts["smallest_gap_in_process_seconds"] is None
    assert counts["smallest_gap_after_another_process_seconds"] is None


def test_unknown_hosts_and_loopback_are_not_counted(clock: _Clock, transport: _Transport) -> None:
    door = WebDoor(_policy())

    _send(door, f"{OTHER}-a", clock)
    _send(door, f"{OTHER}-b", clock)
    _send(door, "http://127.0.0.1:8080/search", clock)

    assert len(transport.calls) == 3
    assert door.request_counts() == {}


def test_reset_forgets_the_committed_doors_counts(
    clock: _Clock, transport: _Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    web_door.send(Request(f"{OPEN_LIBRARY}a"), owner=object(), wait=clock.wait, timeout=5).close()
    assert web_door.request_counts()["open-library"]["requests"] == 1

    web_door.reset()

    assert web_door.request_counts() == {}


class _Responder:
    def answer_saved_result(self, saved_input: Any) -> dict[str, Any]:
        raise AssertionError("no saved result is asked for")

    def miss(self, question: str) -> BaseException:
        return AssertionError(question)

    def unreplayable(self, reason: str) -> BaseException:
        return AssertionError(reason)


def test_a_night_replay_counts_nothing(clock: _Clock, transport: _Transport, tmp_path: Path) -> None:
    door = WebDoor(_policy())

    with saved_results.answering_saved_results(_Responder(), tmp_path / "replay"):
        _send(door, f"{PACED}-a", clock)
        _send(door, f"{PACED}-b", clock)

    assert len(transport.calls) == 2
    assert door.request_counts() == {}


def test_an_entry_whose_files_are_unusable_is_listed_with_a_code_and_no_path(
    clock: _Clock, transport: _Transport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "PATH-MARKER-1391" / "a-file"
    blocker.parent.mkdir()
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv(cross_process_pacing.WEB_DOOR_DIR_ENV, str(blocker / "web-door"))
    door = WebDoor(_policy())

    _send(door, f"{PACED}-a", clock)
    with pytest.raises(web_door.WebDoorStateUnavailable):
        _send(door, "https://capped.example.test/a", clock)

    assert "PATH-MARKER-1391" in json.dumps(web_door.entries_with_unusable_files())
    counts = door.request_counts()
    assert counts["paced"]["unusable_files"] == "ENOTDIR"
    assert counts["capped"] == {
        "requests": 0,
        "smallest_gap_seconds": None,
        "smallest_gap_in_process_seconds": None,
        "smallest_gap_after_another_process_seconds": None,
        "min_delay_seconds": 0.0,
        "has_cap": True,
        "unusable_files": "ENOTDIR",
    }
    assert "PATH-MARKER-1391" not in json.dumps(counts)


def test_files_that_fail_after_their_first_use_are_listed_by_code_not_by_their_text(
    clock: _Clock, transport: _Transport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "PATH-MARKER-1391" / "web-door"
    monkeypatch.setenv(cross_process_pacing.WEB_DOOR_DIR_ENV, str(directory))
    door = WebDoor(_policy())
    _send(door, f"{PACED}-a", clock)
    # The state file becomes a symbolic link, which the door never follows: its read fails (ELOOP).
    state = directory / "paced.json"
    state.unlink()
    state.symlink_to(tmp_path / "elsewhere.json")

    _send(door, f"{PACED}-b", clock)

    assert "PATH-MARKER-1391" in json.dumps(web_door.entries_with_unusable_files())
    counts = door.request_counts()["paced"]
    assert counts["unusable_files"] == "ELOOP"
    assert counts["requests"] == 2


# ── The workflow log ──────────────────────────────────────────────────────


class _SendingStage:
    """A Russian-edition stage that only sends *urls* through the committed door."""

    def __init__(self, clock: _Clock, urls: list[str], prepare_seconds: float = 0.0) -> None:
        self.clock = clock
        self.urls = urls
        self.prepare_seconds = prepare_seconds

    def complete(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        for url in self.urls:
            with web_door.admit(url, owner=self, wait=self.clock.wait) as admission:
                # The caller prepares its request after the pause: the gap grows by that.
                self.clock.pass_time(self.prepare_seconds)
                admission.open(Request(url), timeout=5).close()
        return {"status": "skipped", "reason": "test_stage"}


def _weekly_run(tmp_path: Path, stage: Any) -> tuple[Path, Any]:
    adapters = deterministic_adapters()
    adapters.russian_edition_completion = stage
    return _run_weekly(tmp_path, adapters, **{SWITCH: True})


def _door_entries(result: Any) -> list[dict[str, Any]]:
    return [entry for entry in result.log if entry.get("stage") == STAGE_NAME]


def test_the_weekly_run_logs_each_entrys_requests_and_smallest_gap(
    clock: _Clock, transport: _Transport, tmp_path: Path
) -> None:
    urls = [f"{OPEN_LIBRARY}{letter}" for letter in "abc"] + [f"{OTHER}-unknown"]
    # Each gap is the delay and 0.4 ms, which the log rounds down to the millisecond.
    output_dir, result = _weekly_run(tmp_path, _SendingStage(clock, urls, prepare_seconds=0.0004))

    assert result.outcome.value.startswith("completed")
    delay = next(entry for entry in committed_policy().entries if entry.id == "open-library").min_delay_seconds
    (entry,) = _door_entries(result)
    assert entry["status"] == "ok"
    assert entry["detail"] == {
        "entries": {
            "open-library": {
                "requests": 3,
                "smallest_gap_seconds": delay,
                "smallest_gap_in_process_seconds": delay,
                "smallest_gap_after_another_process_seconds": None,
                "min_delay_seconds": delay,
                "has_cap": False,
                "unusable_files": None,
            }
        }
    }
    stages = [str(logged.get("stage")) for logged in result.log]
    assert stages.index(STAGE_NAME) < stages.index("health")
    (written,) = [
        logged
        for logged in json.loads((output_dir / "workflow-log.json").read_text(encoding="utf-8"))
        if logged.get("stage") == STAGE_NAME
    ]
    assert written["detail"] == entry["detail"]


def test_the_workflow_log_holds_no_path_of_an_unusable_directory(
    clock: _Clock, transport: _Transport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocker = tmp_path / "PATH-MARKER-1391" / "a-file"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv(cross_process_pacing.WEB_DOOR_DIR_ENV, str(blocker / "web-door"))

    output_dir, result = _weekly_run(tmp_path / "run", _SendingStage(clock, [f"{OPEN_LIBRARY}a"]))

    assert "PATH-MARKER-1391" in json.dumps(web_door.entries_with_unusable_files())
    (entry,) = _door_entries(result)
    assert entry["detail"]["entries"]["open-library"]["unusable_files"] == "ENOTDIR"
    assert "PATH-MARKER-1391" not in (output_dir / "workflow-log.json").read_text(encoding="utf-8")


def test_an_entry_with_no_request_is_left_out_of_the_log(clock: _Clock, transport: _Transport, tmp_path: Path) -> None:
    _output_dir, result = _weekly_run(tmp_path, _SendingStage(clock, []))

    (entry,) = _door_entries(result)
    assert entry["detail"] == {"entries": {}}


class _LoggingRun:
    """The one part of a run's context the stage uses: its log."""

    def __init__(self) -> None:
        self.logged: list[tuple[str, str, dict[str, Any]]] = []

    def log_stage(self, stage: str, status: str, **extra: Any) -> None:
        self.logged.append((stage, status, extra))


def test_in_a_night_replay_the_stage_logs_no_entry(clock: _Clock, transport: _Transport, tmp_path: Path) -> None:
    workflow = WeeklyWorkflow(deterministic_adapters())
    web_door.send(Request(f"{OPEN_LIBRARY}a"), owner=object(), wait=clock.wait, timeout=5).close()
    replayed, live = _LoggingRun(), _LoggingRun()

    with saved_results.answering_saved_results(_Responder(), tmp_path / "replay"):
        workflow._record_web_door_counts(cast(Any, replayed))
    workflow._record_web_door_counts(cast(Any, live))

    assert replayed.logged == []
    assert [(stage, status) for stage, status, _extra in live.logged] == [(STAGE_NAME, "ok")]


def test_the_log_rounds_seconds_down_and_holds_only_safe_names_and_codes() -> None:
    detail = log_detail(
        {
            "kirkus": {
                "requests": 2,
                "smallest_gap_seconds": 9.99999,
                "smallest_gap_in_process_seconds": 9.99999,
                "smallest_gap_after_another_process_seconds": None,
                "min_delay_seconds": 10.0,
                "has_cap": False,
                "unusable_files": "/home/someone/PATH-MARKER-1391: Permission denied",
            },
            "www.example.test/odd": {"requests": 1, "min_delay_seconds": 0.0},
        }
    )

    assert detail == {
        "entries": {
            "kirkus": {
                "requests": 2,
                # Rounded down to the millisecond: a gap below the delay never reads as the delay.
                "smallest_gap_seconds": 9.999,
                "smallest_gap_in_process_seconds": 9.999,
                "smallest_gap_after_another_process_seconds": None,
                "min_delay_seconds": 10.0,
                "has_cap": False,
                "unusable_files": "unknown",
            }
        }
    }


def test_the_delay_is_rounded_as_the_gaps_are_so_a_gap_at_the_delay_is_not_named() -> None:
    detail = log_detail(
        {
            "fine": {
                "requests": 2,
                "smallest_gap_seconds": 2.2507,
                "smallest_gap_in_process_seconds": 2.2507,
                "min_delay_seconds": 2.2505,
            },
            "short": {
                "requests": 2,
                "smallest_gap_seconds": 2.2495,
                "smallest_gap_in_process_seconds": 2.2495,
                "min_delay_seconds": 2.2505,
            },
        }
    )

    assert detail["entries"]["fine"]["min_delay_seconds"] == 2.25
    assert detail["entries"]["fine"]["smallest_gap_in_process_seconds"] == 2.25
    assert _named(health_lines({"stage": STAGE_NAME, "detail": detail})) == [
        "web_door_gap_below_delay=short|2.249|2.25|in_process"
    ]
    # Run health rounds what it reads the same way, whoever wrote the log.
    raw = {"fine": _counts(smallest_gap_in_process_seconds=2.2504, min_delay_seconds=2.2505)}
    assert _named(health_lines(_logged(raw))) == []


# ── Run health ────────────────────────────────────────────────────────────


def _counts(**keys: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "requests": 4,
        "smallest_gap_seconds": None,
        "smallest_gap_in_process_seconds": None,
        "smallest_gap_after_another_process_seconds": None,
        "min_delay_seconds": 10.0,
        "has_cap": False,
        "unusable_files": None,
    }
    value.update(keys)
    gaps = [
        gap
        for gap in (value["smallest_gap_in_process_seconds"], value["smallest_gap_after_another_process_seconds"])
        if gap is not None
    ]
    if "smallest_gap_seconds" not in keys:
        value["smallest_gap_seconds"] = min(gaps) if gaps else None
    return value


def _logged(entries: Any) -> dict[str, Any]:
    return {"stage": STAGE_NAME, "status": "ok", "detail": {"entries": entries}}


def _named(lines: list[str]) -> list[str]:
    return [line for line in lines if not line.startswith("web_door_requests=")]


def test_run_health_names_an_entry_whose_gap_was_below_the_tables_delay_with_both_numbers() -> None:
    lines = health_lines(_logged({"kirkus": _counts(smallest_gap_in_process_seconds=9.5)}))

    assert _named(lines) == ["web_door_gap_below_delay=kirkus|9.5|10|in_process"]
    assert "web_door_requests=kirkus|4|9.5|10" in lines


@pytest.mark.parametrize("gap", [10.0, 10.001, 90.0])
def test_run_health_says_nothing_of_a_gap_at_or_above_the_tables_delay(gap: float) -> None:
    lines = health_lines(
        _logged(
            {
                "kirkus": _counts(smallest_gap_in_process_seconds=gap, smallest_gap_after_another_process_seconds=gap),
            }
        )
    )

    assert _named(lines) == []


def test_the_wall_clock_tolerance_applies_only_to_a_gap_after_another_processs_request() -> None:
    within = 10.0 - WALL_CLOCK_TOLERANCE_SECONDS / 2
    beyond = 10.0 - WALL_CLOCK_TOLERANCE_SECONDS * 2
    lines = health_lines(
        _logged(
            {
                "a-within": _counts(smallest_gap_after_another_process_seconds=within),
                "b-beyond": _counts(smallest_gap_after_another_process_seconds=beyond),
                "c-in-process": _counts(smallest_gap_in_process_seconds=within),
            }
        )
    )

    assert _named(lines) == [
        "web_door_gap_below_delay=b-beyond|9.8|10|after_another_process",
        "web_door_gap_below_delay=c-in-process|9.95|10|in_process",
    ]
    assert WALL_CLOCK_TOLERANCE_SECONDS < 1.0


def test_run_health_names_an_entry_whose_files_were_unusable_and_what_followed() -> None:
    lines = health_lines(
        _logged(
            {
                "amazon": _counts(requests=0, has_cap=True, unusable_files="EACCES"),
                "kirkus": _counts(requests=2, unusable_files="EROFS"),
            }
        )
    )

    assert _named(lines) == [
        "web_door_files_unusable=amazon|EACCES|refused",
        "web_door_files_unusable=kirkus|EROFS|paced_in_process",
    ]


class _RaisingMapping(dict[str, Any]):
    """An entry whose every read raises something other than a value error."""

    def __getitem__(self, key: str) -> Any:
        raise OverflowError("unreadable")

    def get(self, key: str, default: Any = None) -> Any:
        raise OverflowError("unreadable")


def _health_of(output_dir: Path, capsys: Any) -> tuple[int, list[str]]:
    capsys.readouterr()
    status = run_health(output_dir)
    return status, capsys.readouterr().out.splitlines()


def _rewrite_log(output_dir: Path, change: Any) -> None:
    path = output_dir / "workflow-log.json"
    path.write_text(json.dumps(change(json.loads(path.read_text(encoding="utf-8")))), encoding="utf-8")


def _web_door_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("web_door_")]


def test_run_health_of_a_log_from_before_the_counts_says_nothing(
    clock: _Clock, transport: _Transport, tmp_path: Path, capsys: Any
) -> None:
    output_dir, _result = _weekly_run(tmp_path, _SendingStage(clock, [f"{OPEN_LIBRARY}a"]))
    status, lines = _health_of(output_dir, capsys)
    assert "web_door_requests=open-library|1|none|2" in lines

    _rewrite_log(output_dir, lambda log: [entry for entry in log if entry.get("stage") != STAGE_NAME])

    assert _health_of(output_dir, capsys) == (status, [line for line in lines if not line.startswith("web_door_")])


def test_run_health_reads_the_latest_attempts_entry_only(
    clock: _Clock, transport: _Transport, tmp_path: Path, capsys: Any
) -> None:
    output_dir, _result = _weekly_run(tmp_path, _SendingStage(clock, [f"{OPEN_LIBRARY}a"]))
    assert _web_door_lines(_health_of(output_dir, capsys)[1])

    # A later attempt of the date began and stopped before its counts.
    _rewrite_log(output_dir, lambda log: [*log, {"stage": "operation-start", "status": "ok"}])

    assert _web_door_lines(_health_of(output_dir, capsys)[1]) == []


def test_run_health_goes_on_when_reading_the_counts_fails(
    clock: _Clock, transport: _Transport, tmp_path: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from autoscout import web_door_health

    output_dir, _result = _weekly_run(tmp_path, _SendingStage(clock, []))
    status, lines = _health_of(output_dir, capsys)

    def broken(entry: Any) -> list[str]:
        raise OverflowError("int too large")

    monkeypatch.setattr(web_door_health, "health_lines", broken)
    after_status, after = _health_of(output_dir, capsys)

    assert after_status == status
    assert "web_door_counts=unreadable" in after
    assert [line for line in after if not line.startswith("web_door_")] == [
        line for line in lines if not line.startswith("web_door_")
    ]


@pytest.mark.parametrize(
    "field",
    [
        "requests",
        "min_delay_seconds",
        "smallest_gap_seconds",
        "smallest_gap_in_process_seconds",
        "smallest_gap_after_another_process_seconds",
    ],
)
def test_a_huge_integer_in_any_number_is_unreadable_and_never_printed(field: str) -> None:
    huge = 10**400
    lines = health_lines(_logged({"broken": _counts(**{field: huge}), "kirkus": _counts()}))

    assert lines == ["web_door_entry_unreadable=broken", "web_door_requests=kirkus|4|none|10"]
    assert str(huge)[:20] not in "\n".join(lines)


def test_a_name_that_is_not_a_host_policy_id_is_never_printed() -> None:
    lines = health_lines(_logged({"www.example.test|x": _counts(smallest_gap_in_process_seconds=1.0)}))

    assert lines == ["web_door_entry_unreadable=(unnamed)"]


@pytest.mark.parametrize(
    "value",
    [
        "not an object",
        {"requests": "four", "min_delay_seconds": 10.0},
        {"requests": 4},
        _counts(smallest_gap_in_process_seconds=-1.0),
        _counts(smallest_gap_in_process_seconds=float("nan")),
        _counts(has_cap="yes"),
        _counts(unusable_files="/home/someone/.local/state"),
        _counts(requests=True),
        _counts(min_delay_seconds=86_401.0),
        _counts(requests=10**10),
        _RaisingMapping(),
    ],
)
def test_run_health_names_a_malformed_entry_as_unreadable_and_goes_on(value: Any) -> None:
    lines = health_lines(_logged({"broken": value, "kirkus": _counts(smallest_gap_in_process_seconds=9.0)}))

    assert lines == [
        "web_door_entry_unreadable=broken",
        "web_door_requests=kirkus|4|9|10",
        "web_door_gap_below_delay=kirkus|9|10|in_process",
    ]


@pytest.mark.parametrize("detail", [None, "text", {"entries": ["kirkus"]}, {}])
def test_run_health_names_an_unreadable_detail(detail: Any) -> None:
    assert health_lines({"stage": STAGE_NAME, "status": "ok", "detail": detail}) == ["web_door_counts=unreadable"]


def test_a_finding_changes_neither_the_runs_outcome_nor_the_editors_summary_nor_run_healths_status(
    clock: _Clock, transport: _Transport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    quiet_dir, quiet = _weekly_run(tmp_path / "quiet", _SendingStage(clock, []))
    capsys.readouterr()
    quiet_status = run_health(quiet_dir)
    quiet_lines = capsys.readouterr().out.splitlines()

    below = {"kirkus": _counts(smallest_gap_in_process_seconds=1.0, has_cap=True, unusable_files="EACCES")}
    monkeypatch.setattr(web_door, "request_counts", lambda: below)
    found_dir, found = _weekly_run(tmp_path / "found", _SendingStage(clock, []))
    capsys.readouterr()
    assert run_health(found_dir) == quiet_status
    found_lines = capsys.readouterr().out.splitlines()

    assert "web_door_gap_below_delay=kirkus|1|10|in_process" in found_lines
    assert "web_door_files_unusable=kirkus|EACCES|refused" in found_lines
    assert not any(line.startswith("web_door_") for line in quiet_lines)
    assert found.outcome == quiet.outcome
    assert render_workflow_result(found, include_progress=False) == render_workflow_result(
        quiet, include_progress=False
    )
    assert "kirkus" not in render_workflow_result(found, include_progress=False)


def test_a_count_that_raises_is_logged_as_not_recorded_and_the_run_goes_on(
    clock: _Clock, transport: _Transport, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    def broken() -> dict[str, Any]:
        raise RuntimeError("counts gone")

    monkeypatch.setattr(web_door, "request_counts", broken)
    output_dir, result = _weekly_run(tmp_path, _SendingStage(clock, []))

    assert result.outcome.value.startswith("completed")
    (entry,) = _door_entries(result)
    # Never "failed": that status names what stopped a run.
    assert entry["status"] == "ok"
    assert entry["detail"] == {"status": "not_recorded", "reason": "counts_unavailable", "error": "RuntimeError"}
    capsys.readouterr()
    run_health(output_dir)
    assert "web_door_counts=not_recorded" in capsys.readouterr().out.splitlines()


# ── Entry ids and the log's sanitizer ─────────────────────────────────────


def _ids_the_log_drops(entry_ids: list[str]) -> list[str]:
    """The ids whose ``web-door`` entry the workflow log's sanitizer drops, on the path the log is written through."""
    from autoscout.weekly_workflow import _sanitized_log_entry

    counts = {entry_id: _counts() for entry_id in entry_ids}
    detail = log_detail(counts)
    written = _sanitized_log_entry({"stage": STAGE_NAME, "status": "ok", "detail": detail})
    kept = written.get("detail", {}).get("entries", {})
    return [entry_id for entry_id in entry_ids if kept.get(entry_id) != detail["entries"][entry_id]]


def test_every_committed_host_policy_id_survives_the_workflow_logs_sanitizer() -> None:
    entry_ids = [entry.id for entry in committed_policy().entries]
    # The check itself: an id holding a word the sanitizer filters is dropped.
    assert _ids_the_log_drops(["tokenbooks"]) == ["tokenbooks"]

    dropped = _ids_the_log_drops(entry_ids)

    assert dropped == [], (
        f"the workflow log's sanitizer drops the Web Door counts of Host Policy entries {dropped}: an id that "
        "holds a word it filters (weekly_workflow.DELETE_FROM_LOG) vanishes from the log and from run health. "
        "Pick another id in configs/host-policy.json, or exempt it in the sanitizer deliberately."
    )

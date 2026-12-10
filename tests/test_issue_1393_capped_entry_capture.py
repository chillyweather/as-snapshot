"""Amazon Charts on the capped ``amazon`` entry: no redirect, no retry, no second source after a refusal, room for both requests (#1393).

Every test replaces only the Web Door's transport, so the real door paces,
counts and refuses. Waits move the pacing clock instead of sleeping.
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from email.message import Message
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from autoscout import cross_process_pacing
from autoscout import list_page_run
from autoscout import web_door
from autoscout.host_policy import parse_policy
from autoscout.source_collection import prepare_codex_extraction_worklist
from autoscout.source_collectors import CollectorRunError
from autoscout.source_collectors import fetch_agent_source_page
from autoscout.source_problem_notes import source_problem_notes
from tests import test_issue_1005_capture_retry as retry
from tests import test_source_amazon_charts as us
from tests.door_fakes import DoorSeam
from tests.door_fakes import page_response
from tests.door_fakes import redirect
from tests.pacing_clock import Pauses
from tests.pacing_clock import moving_pause
from tests.test_issue_1391_pacing_across_processes import URL as PACED_URL
from tests.test_issue_1391_pacing_across_processes import _Child
from tests.test_issue_1391_pacing_across_processes import _document

AMAZON_DELAY = 90.0
DE_LANDING = "https://www.amazon.de/charts"
DE_DATED = "https://www.amazon.de/charts/2026-07-26/mostread/nonfiction"
RUN_DATE = us.WEEK_REFERENCE.isoformat()
ROBOT_CHECK = b"<html><title>Robot Check</title>Enter the characters you see below.</html>"


class Site:
    """A scripted web: each URL answers its steps in turn, the last one repeating; each request is stamped."""

    def __init__(self, clock: Any, script: dict[str, list[tuple[Any, ...]]]) -> None:
        self.clock = clock
        self.script = {url: list(steps) for url, steps in script.items()}
        self.requests: list[str] = []
        self.times: list[float] = []

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        url = request.full_url
        self.requests.append(url)
        self.times.append(self.clock())
        steps = self.script.get(url)
        if steps is None:
            raise AssertionError(f"the Web Door sent {url}, which no step answers")
        step = steps.pop(0) if len(steps) > 1 else steps[0]
        kind = step[0]
        if kind == "ok":
            return page_response(url, step[1])
        if kind == "redirect":
            raise redirect(url, step[1], status=301)
        if kind == "http":
            headers = Message()
            for name, value in (step[2] if len(step) > 2 else {}).items():
                headers[name] = value
            raise HTTPError(url, step[1], "refused", headers, BytesIO(ROBOT_CHECK))
        if kind == "timeout":
            self.clock.advance(timeout)
            raise TimeoutError("fake socket timeout")
        raise AssertionError(f"unknown step {step!r}")

    def amazon(self) -> list[str]:
        return [url for url in self.requests if ".amazon." in url]


def _us(**overrides: Any) -> dict[str, Any]:
    return us.source(extraction_method="agent-extraction-live", **overrides)


def _de() -> dict[str, Any]:
    return _us(name="Amazon.de Charts", url=DE_LANDING)


OK = {
    us.LANDING_URL: [("ok", us.LANDING_HTML)],
    us.DATED_URL: [("ok", us.CHART_HTML)],
    DE_LANDING: [("ok", us.LANDING_HTML)],
    DE_DATED: [("ok", us.CHART_HTML)],
}


@pytest.fixture
def clock(pacing_clock: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(list_page_run, "default_pause", moving_pause)
    return pacing_clock


def _site(door_seam: DoorSeam, clock: Any, **changed: list[tuple[Any, ...]]) -> Site:
    script = dict(OK)
    for url, steps in changed.items():
        script[{"us_landing": us.LANDING_URL, "us_dated": us.DATED_URL, "de_landing": DE_LANDING}[url]] = steps
    return door_seam.transport(Site(clock, script))


def _night(tmp_path: Path, clock: Any, sources: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"run_date": RUN_DATE, "sources": sources}), encoding="utf-8")
    result = prepare_codex_extraction_worklist(
        config, tmp_path / "run", RUN_DATE, live=True, monotonic=clock, sleep=moving_pause
    )
    return {run["source_name"]: run for run in result.source_runs}


def _fetch(source: dict[str, Any], tmp_path: Path) -> Any:
    return fetch_agent_source_page(tmp_path / "config.json", tmp_path, source, reference_date=us.WEEK_REFERENCE)


# ── 1. Neither Amazon Charts request follows a redirect ────────────────────


def test_a_landing_page_that_redirects_sends_one_amazon_request_and_fails_as_a_wrong_target(
    door_seam: DoorSeam, clock: Any, tmp_path: Path
) -> None:
    site = _site(door_seam, clock, us_landing=[("redirect", "https://www.amazon.com/charts/")])
    with pytest.raises(CollectorRunError) as moved:
        _fetch(_us(), tmp_path)
    assert moved.value.debug_metadata["safe_failure_status"] == "wrong_target"
    assert moved.value.debug_metadata["http_status"] == "301"
    assert site.requests == [us.LANDING_URL]


def test_a_dated_chart_that_redirects_sends_two_requests_the_amazon_delay_apart_and_never_its_target(
    door_seam: DoorSeam, clock: Any, tmp_path: Path
) -> None:
    site = _site(door_seam, clock, us_dated=[("redirect", DE_DATED)])
    with pytest.raises(CollectorRunError) as moved:
        _fetch(_us(), tmp_path)
    assert moved.value.debug_metadata["safe_failure_status"] == "wrong_target"
    assert site.requests == [us.LANDING_URL, us.DATED_URL]
    assert [later - earlier for earlier, later in pairwise(site.times)] == [AMAZON_DELAY]


# ── 2. The retry pass never retries a source on a capped entry ─────────────


def _ranking_source(url: str) -> dict[str, Any]:
    return retry.single_page_source("Ranking", url)


_TIMEOUT = (("timeout_after", 1.0), "failed", "request_timeout")
_RATE_LIMITED = (("429", 5), "skipped", "source_blocked")


@pytest.mark.parametrize(
    ("url", "retried", "failure"),
    [
        ("https://retry.test/ranking", True, _TIMEOUT),
        ("https://retry.test/ranking", True, _RATE_LIMITED),
        # Kirkus has an entry without a cap: retried after a timeout, as before this branch.
        ("https://www.kirkusreviews.com/ranking", True, _TIMEOUT),
        ("https://www.amazon.com/ranking", False, _TIMEOUT),
        ("https://www.amazon.com/ranking", False, _RATE_LIMITED),
    ],
    ids=["unknown-host-timeout", "unknown-host-429", "entry-without-a-cap-timeout", "capped-timeout", "capped-429"],
)
def test_only_a_source_on_an_entry_without_a_cap_is_retried(
    pacing_clock: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    retried: bool,
    failure: tuple[tuple[Any, ...], str, str],
) -> None:
    first, kept_status, kept_reason = failure
    # A host's delay (Kirkus: 10 s) is waited on the pacing clock.
    monkeypatch.setattr(list_page_run, "default_pause", moving_pause)
    clock = retry.FakeClock()
    opener = retry.ScriptedOpener(monkeypatch, clock, [first, ("ok", retry.ONE_PAGE_SECONDS)])

    result = retry.capture(tmp_path, clock, retry.FakeSleep(clock), [_ranking_source(url)])

    run = retry.run_for(result, "Ranking")
    if retried:
        assert len(opener.urls) == 2
        assert run["status"] == "codex-captured"
        assert len(run["capture_attempts"]) == 2
    else:
        # The first attempt's failure is the final record; nothing more was sent.
        assert opener.urls == [url]
        assert run["status"] == kept_status
        assert run["debug_metadata"]["safe_failure_status"] == kept_reason
        # A source that was never retry-eligible records no attempts beside its one run.
        assert "capture_attempts" not in run


# ── 2. After Amazon refused one Amazon Charts source, the other is not attempted ──


@pytest.mark.parametrize(
    "refusal",
    [("http", 403), ("http", 503), ("http", 429, {"Retry-After": "5"}), ("ok", ROBOT_CHECK.decode())],
    ids=["403", "503", "429", "robot-check-page"],
)
def test_a_refusal_on_the_first_amazon_source_sends_nothing_for_the_second(
    door_seam: DoorSeam, clock: Any, tmp_path: Path, refusal: tuple[Any, ...]
) -> None:
    site = _site(door_seam, clock, us_landing=[refusal])
    runs = _night(tmp_path, clock, [_us(), _de()])

    assert site.amazon() == [us.LANDING_URL]
    second = runs["Amazon.de Charts"]
    assert second["status"] == "failed"
    assert second["debug_metadata"]["safe_failure_status"] == "host_refused_earlier"
    assert second["debug_metadata"]["host_policy_entry"] == "amazon"
    (note,) = [note for note in source_problem_notes(list(runs.values())) if note.source_name == "Amazon.de Charts"]
    assert note.reason == "сайт отказал другому источнику на нём, этот источник не запрашивали"


def test_a_refusal_on_a_source_of_an_entry_without_a_cap_leaves_the_others_attempted(
    door_seam: DoorSeam, clock: Any, tmp_path: Path
) -> None:
    first = retry.single_page_source("First Kirkus", "https://www.kirkusreviews.com/first")
    second = retry.single_page_source("Second Kirkus", "https://www.kirkusreviews.com/second")
    # A source on another host between them takes Kirkus's 10 s, so the second Kirkus request needs no wait.
    between = retry.single_page_source("Between", "https://between.example.test/ranking")
    site = Site(
        clock,
        {
            first["url"]: [("http", 403)],
            between["url"]: [("timeout",)],
            second["url"]: [("ok", retry.list_html(1))],
        },
    )
    door_seam.transport(site)
    runs = _night(tmp_path, clock, [first, {**between, "timeout_seconds": 10}, second])

    assert [url for url in site.requests if "kirkus" in url] == [first["url"], second["url"]]
    assert runs["Second Kirkus"]["debug_metadata"].get("safe_failure_status") != "host_refused_earlier"


def test_a_timeout_on_the_first_amazon_source_does_not_stop_the_second(
    door_seam: DoorSeam, clock: Any, tmp_path: Path
) -> None:
    site = _site(door_seam, clock, us_dated=[("timeout",)])
    runs = _night(tmp_path, clock, [_us(timeout_seconds=10), _de()])

    assert site.amazon() == [us.LANDING_URL, us.DATED_URL, DE_LANDING, DE_DATED]
    assert runs[us.source()["name"]]["debug_metadata"]["safe_failure_status"] in {"request_timeout", "capture_deadline"}
    assert runs["Amazon.de Charts"]["status"] == "codex-captured"


# ── 3. A source needs room in the cap for both of its requests ─────────────


def _spend(slots: int) -> None:
    for number in range(slots):
        web_door.send(
            Request(f"https://www.amazon.co.uk/gp/bestsellers/{number}"), owner=object(), wait=moving_pause, timeout=1
        ).close()


@pytest.mark.parametrize(("spent", "captured"), [(1, True), (2, True), (3, False)], ids=["3-free", "2-free", "1-free"])
def test_an_amazon_charts_source_starts_only_with_room_in_the_cap_for_both_requests(
    door_seam: DoorSeam, clock: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spent: int, captured: bool
) -> None:
    site = door_seam.transport(
        Site(
            clock,
            {**OK, **{f"https://www.amazon.co.uk/gp/bestsellers/{n}": [("ok", "<html></html>")] for n in range(3)}},
        )
    )
    _spend(spent)
    assert web_door.free_cap_slots(us.LANDING_URL) == 4 - spent
    if captured:
        fetched, _debug = _fetch(_us(), tmp_path)
        assert fetched["source_page"] == us.DATED_URL
        assert site.amazon()[spent:] == [us.LANDING_URL, us.DATED_URL]
        return
    # The last spent request has just finished: taking the entry would first wait 90 s.
    pauses = Pauses()
    monkeypatch.setattr(list_page_run, "default_pause", pauses.append)
    with pytest.raises(CollectorRunError) as capped:
        _fetch(_us(), tmp_path)
    assert capped.value.debug_metadata["safe_failure_status"] == "web_door_refused"
    assert capped.value.debug_metadata["web_door_reason_code"] == "cap_used_up"
    assert capped.value.debug_metadata["host_policy_entry"] == "amazon"
    assert site.amazon()[spent:] == []
    assert pauses == []


def test_the_room_is_checked_again_once_the_entry_is_held(
    door_seam: DoorSeam, clock: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two slots are free when the source starts; another process spends one while the source waits for the entry."""
    site = door_seam.transport(
        Site(
            clock,
            {**OK, **{f"https://www.amazon.co.uk/gp/bestsellers/{n}": [("ok", "<html></html>")] for n in range(2)}},
        )
    )
    _spend(2)
    assert web_door.free_cap_slots(us.LANDING_URL) == 2
    state_path = cross_process_pacing.entry("amazon").state_path

    def another_process_spends_one(seconds: float) -> None:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["cap"].append(["another-process", cross_process_pacing.clock()])
        state_path.write_text(json.dumps(state), encoding="utf-8")
        monkeypatch.setattr(list_page_run, "default_pause", moving_pause)
        moving_pause(seconds)

    monkeypatch.setattr(list_page_run, "default_pause", another_process_spends_one)
    with pytest.raises(CollectorRunError) as capped:
        _fetch(_us(), tmp_path)
    assert capped.value.debug_metadata["web_door_reason_code"] == "cap_used_up"
    assert site.amazon()[2:] == []


def test_the_free_slots_are_none_without_a_cap_and_reading_them_spends_none(door_seam: DoorSeam, clock: Any) -> None:
    door_seam.transport(Site(clock, {}))
    assert web_door.free_cap_slots("https://www.kirkus.com/book-reviews/") is None
    assert web_door.free_cap_slots("https://unknown.example.test/") is None
    assert web_door.free_cap_slots(us.LANDING_URL) == 4
    assert web_door.free_cap_slots(DE_LANDING) == 4
    assert web_door.request_counts().get("amazon") is None


def test_the_free_slots_count_another_processes_requests_and_spend_none(tmp_path: Path) -> None:
    capped = _document(delay=0, cap=3)
    spender = _Child(tmp_path, "spender", mode="send", requests=2, policy=capped)
    spender.finish()
    door = web_door.WebDoor(parse_policy(capped))

    assert door.free_cap_slots(f"{PACED_URL}a") == 1
    assert door.free_cap_slots(f"{PACED_URL}a") == 1
    state = json.loads(cross_process_pacing.entry("paced").state_path.read_text(encoding="utf-8"))
    assert len(state["cap"]) == 2


# ── The handoff of the Amazon entry ─────────────────────────────────────────


@pytest.fixture
def amazon_held_by_another_process() -> Iterator[None]:
    """The entry's hold lock, taken as another process's lease takes it."""
    target = cross_process_pacing.entry("amazon")
    assert cross_process_pacing.usable(target)
    descriptor = os.open(target.hold_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def test_an_amazon_entry_another_process_keeps_past_the_handoff_fails_the_source_as_host_busy(
    door_seam: DoorSeam,
    clock: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    amazon_held_by_another_process: None,
) -> None:
    monkeypatch.setattr(cross_process_pacing, "handoff_clock", clock)
    site = _site(door_seam, clock)
    with pytest.raises(CollectorRunError) as busy:
        _fetch(_us(), tmp_path)
    assert busy.value.debug_metadata["safe_failure_status"] == "host_busy"
    assert "could not have its host" in str(busy.value)
    assert site.requests == []


def test_a_night_replay_keeps_the_refusal_memory_and_goes_on_to_the_next_source(
    door_seam: DoorSeam, clock: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """As on the night: the first source's refusal comes from the tape, the second is not asked, the replay goes on."""
    from autoscout import saved_results

    monkeypatch.setattr(saved_results, "replaying", lambda: True)
    next_source = retry.single_page_source("Next List", "https://next.example.test/ranking")
    site = _site(door_seam, clock, us_landing=[("http", 403)])
    site.script[next_source["url"]] = [("ok", retry.list_html(1))]
    runs = _night(tmp_path, clock, [_us(), _de(), next_source])

    assert site.requests == [us.LANDING_URL, next_source["url"]]
    assert runs["Amazon.de Charts"]["debug_metadata"]["safe_failure_status"] == "host_refused_earlier"
    assert runs["Next List"]["debug_metadata"].get("safe_failure_status") != "host_refused_earlier"


def test_the_refusal_memory_lasts_one_capture(door_seam: DoorSeam, clock: Any, tmp_path: Path) -> None:
    site = _site(door_seam, clock, us_landing=[("http", 403)])
    (tmp_path / "first").mkdir()
    (tmp_path / "second").mkdir()
    _night(tmp_path / "first", clock, [_us()])
    clock.advance(1000.0)
    site.requests.clear()

    runs = _night(tmp_path / "second", clock, [_de()])

    assert site.requests == [DE_LANDING, DE_DATED]
    assert runs["Amazon.de Charts"]["status"] == "codex-captured"


# ── 4. The source check skips a source the door refused for this machine or moment ──


def _check(tmp_path: Path, sources: list[dict[str, Any]]) -> tuple[int, str]:
    import contextlib
    import io

    from autoscout.source_check import check_sources

    config = tmp_path / "config.json"
    config.write_text(json.dumps({"run_date": RUN_DATE, "sources": sources}), encoding="utf-8")
    printed = io.StringIO()
    with contextlib.redirect_stdout(printed):
        code = check_sources(config, live=True, effective_date=RUN_DATE)
    return code, printed.getvalue()


def _verdicts(printed: str) -> dict[str, str]:
    names = {"Amazon.de Charts", us.source()["name"], "Refused List"}
    return {name: line.split()[0] for line in printed.splitlines() for name in names if f" {name} " in f" {line} "}


def test_on_a_development_machine_the_check_skips_both_amazon_charts_sources_and_sends_nothing(
    door_seam: DoorSeam, clock: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, cross_process_pacing.DEVELOPMENT)
    site = _site(door_seam, clock)
    code, printed = _check(tmp_path, [_us(), _de()])

    assert site.requests == []
    assert code == 0
    assert _verdicts(printed) == {us.source()["name"]: "skipped", "Amazon.de Charts": "skipped"}
    assert "checked only on the run server" in printed


@pytest.mark.parametrize("spent", [3, 4], ids=["no-room-for-both", "cap-used-up"])
def test_on_the_run_server_with_the_cap_used_up_the_check_skips_amazon_charts_and_sends_nothing(
    door_seam: DoorSeam, clock: Any, tmp_path: Path, spent: int
) -> None:
    site = door_seam.transport(
        Site(
            clock,
            {**OK, **{f"https://www.amazon.co.uk/gp/bestsellers/{n}": [("ok", "<html></html>")] for n in range(4)}},
        )
    )
    _spend(spent)
    site.requests.clear()
    code, printed = _check(tmp_path, [_us(), _de()])

    assert site.requests == []
    assert code == 0
    assert _verdicts(printed) == {us.source()["name"]: "skipped", "Amazon.de Charts": "skipped"}
    assert "request cap is used up" in printed


def test_a_source_on_a_refused_host_still_fails_the_check(door_seam: DoorSeam, clock: Any, tmp_path: Path) -> None:
    site = _site(door_seam, clock)
    refused = {
        "name": "Refused List",
        "family": "media/curated list",
        "url": "https://www.npr.org/sections/books/",
        "active": True,
        "access_status": "open",
        "language": "en",
    }
    code, printed = _check(tmp_path, [refused])

    assert site.requests == []
    assert code == 1
    assert _verdicts(printed) == {"Refused List": "failed"}


@pytest.mark.parametrize(
    "debug",
    [
        # The door refused a later request of the source, after one was sent.
        {"safe_failure_status": "web_door_refused", "web_door_reason_code": "cap_used_up", "source_reached": True},
        # The site answered the request that was sent.
        {"safe_failure_status": "source_blocked", "http_status": "503", "source_reached": False},
    ],
    ids=["refused-after-a-request-was-sent", "failed-after-a-request-was-sent"],
)
def test_a_source_that_failed_after_a_request_was_sent_still_fails_the_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, debug: dict[str, Any]
) -> None:
    from autoscout import source_check
    from autoscout.source_collection import CodexExtractionWorklist

    run = {"source_name": "Refused List", "status": "failed", "reason": "failed", "debug_metadata": debug}
    monkeypatch.setattr(
        source_check,
        "prepare_codex_extraction_worklist",
        lambda *_args, **_kwargs: CodexExtractionWorklist(source_runs=[run]),
    )
    code, printed = _check(tmp_path, [])

    assert code == 1
    assert _verdicts(printed) == {"Refused List": "failed"}


@pytest.mark.parametrize(
    ("debug", "verdict"),
    [
        # A page run's lease refused on a machine that is not the run server: about the machine, nothing sent.
        (
            {
                "safe_failure_status": "list_page_web_door_refused",
                "web_door_reason_code": "run_server_only",
                "source_reached": False,
            },
            "skipped",
        ),
        # A page run's lease refused because its host refuses AutoScout: about the source.
        (
            {
                "safe_failure_status": "list_page_web_door_refused",
                "web_door_reason_code": "host_refused",
                "source_reached": False,
            },
            "failed",
        ),
        # The capture's own deadline, though it names no request: not a door refusal.
        (
            {
                "safe_failure_status": "capture_deadline",
                "web_door_reason_code": "run_server_only",
                "source_reached": False,
            },
            "failed",
        ),
    ],
    ids=["page-run-lease-run-server-only", "page-run-lease-host-refused", "not-a-door-refusal"],
)
def test_the_check_skips_only_a_door_refusal_about_the_machine_or_moment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, debug: dict[str, Any], verdict: str
) -> None:
    from autoscout import source_check
    from autoscout.source_collection import CodexExtractionWorklist

    run = {"source_name": "Refused List", "status": "failed", "reason": "failed", "debug_metadata": debug}
    monkeypatch.setattr(
        source_check,
        "prepare_codex_extraction_worklist",
        lambda *_args, **_kwargs: CodexExtractionWorklist(source_runs=[run]),
    )
    code, printed = _check(tmp_path, [])

    assert _verdicts(printed) == {"Refused List": verdict}
    assert code == (1 if verdict == "failed" else 0)


def test_in_the_check_the_amazon_source_not_requested_after_a_refusal_is_skipped(
    door_seam: DoorSeam, clock: Any, tmp_path: Path
) -> None:
    site = _site(door_seam, clock, us_landing=[("http", 403)])
    code, printed = _check(tmp_path, [_us(), _de()])

    assert site.amazon() == [us.LANDING_URL]
    verdicts = _verdicts(printed)
    assert verdicts["Amazon.de Charts"] == "skipped"
    assert "refused another source in this check" in printed
    # The refused source reads as it did before this branch: a block is skipped, and the exit code stays 0.
    assert verdicts[us.source()["name"]] == "skipped"
    assert code == 0


def test_another_processes_request_just_inside_the_caps_window_still_takes_a_slot(
    door_seam: DoorSeam, clock: Any
) -> None:
    door_seam.transport(Site(clock, {}))
    window = web_door.committed_door().policy.entry_for_url(us.LANDING_URL).cap.window_seconds  # type: ignore[union-attr]
    target = cross_process_pacing.entry("amazon")
    target.state_path.parent.mkdir(parents=True, exist_ok=True)
    target.state_path.write_text(
        json.dumps(
            {
                "format_version": 1,
                "entry": "amazon",
                "last_request": None,
                "holder": None,
                "cap": [["another-process", cross_process_pacing.clock() - window + 30]],
            }
        ),
        encoding="utf-8",
    )
    assert web_door.free_cap_slots(us.LANDING_URL) == 3

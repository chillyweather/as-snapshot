"""The Kirkus pass, list page runs and the probe's paced paths go through the Web Door (#1389).

A request the door refuses is a named failure of its source, never a silent
drop and never a request that got no answer. The Kirkus pass opens its request
on a worker thread with the admission its caller's ``admit`` gave, so a
request given up before the worker opened it is never sent.

Each refusal test runs on a door whose Host Policy refuses the host, with a
transport that fails the test if it is reached.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any
from urllib.request import Request

import pytest

import autoscout.kirkus_precollection as step
import autoscout.source_probe as probe
from autoscout import kirkus_listing
from autoscout import list_page_run
from autoscout import web_door
from autoscout.host_policy import parse_policy
from autoscout.kirkus_listing import listing_page_url
from autoscout.source_collectors import CollectorRunError
from autoscout.source_collectors import fetch_agent_source_page
from tests.pacing_clock import PacingClock
from tests.pacing_clock import moving_pause
from tests.test_kirkus_listing import FAMILY
from tests.test_kirkus_listing import LISTING
from tests.test_kirkus_listing import REFERENCE
from tests.test_kirkus_listing import SOURCE
from tests.test_kirkus_listing import SOURCE_URL
from tests.test_kirkus_listing import _clock
from tests.test_kirkus_listing import _pass_config
from tests.test_list_page_run import BASE
from tests.test_list_page_run import _page_html
from tests.test_list_page_run import _Response
from tests.test_list_page_run import _source


def _refusing(monkeypatch: pytest.MonkeyPatch, *domains: str) -> None:
    """Make the committed door one whose Host Policy refuses *domains*; the transport fails the test if reached."""
    policy = parse_policy(
        {
            "format_version": 1,
            "entries": [
                {
                    "id": "refused-site",
                    "domains": list(domains),
                    "access": "refused",
                    "min_delay_seconds": 0,
                    "basis": "a test's refusal",
                }
            ],
        }
    )
    door = web_door.WebDoor(policy)
    monkeypatch.setattr(web_door, "committed_door", lambda: door)
    monkeypatch.setattr(web_door, "transport", _unreachable)


def _unreachable(request: Request, timeout: float, handlers: Any = ()) -> Any:
    raise AssertionError(f"the transport was reached for {request.full_url}")


def _refusal(url: str) -> web_door.HostRefused:
    return web_door.HostRefused(url.split("/")[2], "the host refuses AutoScout")


# ── The Kirkus pass ───────────────────────────────────────────────────────


def test_a_kirkus_pass_whose_host_the_door_refuses_fails_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    _refusing(monkeypatch, "kirkusreviews.com")

    report = step.weekly_stage(_pass_config(tmp_path), tmp_path / "run", REFERENCE, pause=moving_pause)

    assert (report["status"], report["reason_code"]) == ("not_collected", "kirkus_web_door_refused")
    attempt = json.loads((tmp_path / "state" / "kirkus-collection-attempt.json").read_text())
    assert (attempt["status"], attempt["reason_code"]) == ("not_collected", "kirkus_web_door_refused")
    assert "http_status" not in attempt


def test_a_kirkus_refusal_carries_the_doors_reason_code_and_entry_and_is_never_retried(
    monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    _refusing(monkeypatch, "kirkusreviews.com")
    fetched: list[str] = []

    def fetch(url: str) -> Any:
        fetched.append(url)
        return step.fetch_page(url)

    with pytest.raises(kirkus_listing.KirkusRefusedError) as refused:
        kirkus_listing.collect(SOURCE, REFERENCE, fetch, moving_pause)

    assert refused.value.reason_code == "kirkus_web_door_refused"
    assert (refused.value.door_reason_code, refused.value.entry_id) == ("host_refused", "refused-site")
    assert "host_refused" in str(refused.value) and "refused-site" in str(refused.value)
    # The door refused before the fetch ran, and the listing page is not asked again.
    assert fetched == []


def test_a_kirkus_request_the_door_refuses_on_the_worker_fails_the_pass_and_is_never_retried(
    monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    sent: list[str] = []

    def refusing_transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
        sent.append(request.full_url)
        raise _refusal(request.full_url)

    monkeypatch.setattr(web_door, "transport", refusing_transport)
    kept: list[BaseException] = []
    monkeypatch.setattr(step, "keep_exception", lambda exc, _stage: kept.append(exc) or {})

    with pytest.raises(kirkus_listing.KirkusRefusedError) as refused:
        kirkus_listing.collect(SOURCE, REFERENCE, step.fetch_page, moving_pause)

    assert refused.value.door_reason_code == "host_refused"
    # A request with no answer would be asked once more; a refused one is not.
    assert sent == [listing_page_url(1)]
    assert kept == []


# ── The worker thread opens with the caller's admission ──────────────────


def test_a_kirkus_request_opens_on_its_worker_through_the_callers_admission(
    monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    opened_on: list[str] = []

    def transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
        opened_on.append(threading.current_thread().name)
        return _Response(request.full_url, LISTING[1])

    monkeypatch.setattr(web_door, "transport", transport)
    url = listing_page_url(1)

    with web_door.admit(url, owner=object(), wait=moving_pause) as admission:
        page = step.fetch_page(url)
        # The worker spent the admission: one admission opens one request.
        with pytest.raises(web_door.WebDoorUsageError, match="opens one request"):
            admission.open(Request(url), timeout=1)

    assert page["status"] == 200 and page["resolved_url"] == url
    assert opened_on and opened_on != [threading.current_thread().name]


def test_a_kirkus_fetch_outside_an_admission_is_a_usage_error_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(web_door.WebDoorUsageError, match="web_door.admit"):
        step.fetch_page(listing_page_url(1))


def test_an_abandoned_kirkus_request_whose_worker_had_not_opened_is_never_sent(
    monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)
    monkeypatch.setattr(step, "REQUEST_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(step, "ABANDON_GRACE_SECONDS", 0.05)
    kept: list[BaseException] = []
    monkeypatch.setattr(step, "keep_exception", lambda exc, _stage: kept.append(exc) or {})
    release, done = threading.Event(), threading.Event()
    answers: list[Any] = []

    def held_back(work: Callable[[], Any]) -> Callable[[], None]:
        # The worker starts its request only once the test lets it, after the admit block has ended.
        def run() -> None:
            release.wait(10)
            answers.append(work())
            done.set()

        return run

    monkeypatch.setattr(step, "keeping_stage", held_back)
    url = listing_page_url(1)

    with web_door.admit(url, owner=object(), wait=moving_pause):
        page = step.fetch_page(url)
    release.set()

    assert page["abandoned"] is True
    assert done.wait(10)
    # The worker's open was refused after the block, so the transport was never reached; that is no
    # unexpected error worth a traceback.
    assert kept == []


# ── The list page run and its capture ────────────────────────────────────


@pytest.mark.parametrize("refused_at", ["lease", "page 2"])
def test_a_list_page_run_the_door_refuses_fails_the_source_by_name(
    refused_at: str, monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    monkeypatch.setattr(list_page_run, "default_pause", moving_pause)
    if refused_at == "lease":
        _refusing(monkeypatch, "lists.example.test")
    else:

        def transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
            if "page=" in request.full_url:
                raise _refusal(request.full_url)
            return _Response(request.full_url, _page_html([1, 2, 3]))

        monkeypatch.setattr(web_door, "transport", transport)

    with pytest.raises(CollectorRunError) as raised:
        fetch_agent_source_page(Path("."), Path("."), _source(), reference_date=date(2026, 12, 3))

    assert raised.value.status == "failed"
    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_web_door_refused"
    assert "host_refused" in str(raised.value)


def test_collect_list_page_run_names_a_refused_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    _refusing(monkeypatch, "lists.example.test")
    run = list_page_run.ListPageRun.from_source(_source())
    assert run is not None
    fetched: list[int] = []

    with pytest.raises(list_page_run.ListPageRunError) as raised:
        list_page_run.collect_list_page_run(run, lambda number, _url: (fetched.append(number), ("", ""))[1])

    assert raised.value.reason_code == list_page_run.FAILURE_WEB_DOOR_REFUSED
    assert "host_refused" in str(raised.value) and "refused-site" in str(raised.value)
    assert fetched == []


def test_collect_list_page_run_names_a_page_the_door_refuses_after_granting_its_lease(
    monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    # The run's pages differ only in their query and an entry's allowed paths match the path alone, so
    # the entry refuses page 2 by its cap: one request, which page 1 spends.
    policy = parse_policy(
        {
            "format_version": 1,
            "entries": [
                {
                    "id": "one-page-site",
                    "hosts": ["lists.example.test"],
                    "access": "allowed",
                    "min_delay_seconds": 0,
                    "cap": {"requests": 1, "window_seconds": 600},
                    "basis": "a test's entry that allows one request",
                }
            ],
        }
    )
    door = web_door.WebDoor(policy)
    monkeypatch.setattr(web_door, "committed_door", lambda: door)
    sent: list[str] = []

    def transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
        sent.append(request.full_url)
        return _Response(request.full_url, _page_html([1, 2, 3]))

    monkeypatch.setattr(web_door, "transport", transport)
    run = list_page_run.ListPageRun.from_source(_source())
    assert run is not None

    def fetch_page(_number: int, url: str) -> tuple[str, str]:
        with web_door.admitted(url).open(Request(url), timeout=1) as response:
            return response.read().decode("utf-8"), url

    with pytest.raises(list_page_run.ListPageRunError) as raised:
        list_page_run.collect_list_page_run(run, fetch_page, wait=moving_pause)

    assert raised.value.reason_code == list_page_run.FAILURE_WEB_DOOR_REFUSED
    assert "cap_used_up" in str(raised.value) and "one-page-site" in str(raised.value)
    # The lease was granted and page 1 sent; page 2 was refused at its admit and never sent.
    assert sent == [BASE]


# ── The probe ─────────────────────────────────────────────────────────────


def _probe(tmp_path: Path, url: str, **candidate: Any) -> dict[str, Any]:
    report, _code = probe.run_source_candidate_probe(
        [url],
        ["Refused candidate"],
        ["media/curated list"],
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
        **candidate,
    )
    (result,) = report["candidates"]
    return dict(result)


@pytest.mark.parametrize("page_run", [True, False], ids=["declared page run", "plain page"])
def test_a_probe_the_door_refuses_names_the_refusal(
    page_run: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    _refusing(monkeypatch, "lists.example.test")
    monkeypatch.setattr(list_page_run, "default_pause", moving_pause)
    metadata = {field: _source()[field] for field in list_page_run.LIST_PAGE_RUN_FIELDS} if page_run else {}

    result = _probe(tmp_path, BASE, contract_metadata=[metadata])

    assert (result["outcome"], result["reason_code"]) == ("reject", "web_door_refused")
    assert "host_refused" in result["reason"] and "refused-site" in result["reason"]


def test_a_kirkus_probe_the_door_refuses_names_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    _refusing(monkeypatch, "kirkusreviews.com")
    monkeypatch.setattr(kirkus_listing, "default_pause", moving_pause)
    monkeypatch.setattr(probe, "date", _clock(REFERENCE))

    result = _probe(tmp_path, SOURCE_URL, contract_families=[FAMILY], contract_metadata=[SOURCE])

    assert (result["outcome"], result["reason_code"]) == ("reject", "kirkus_web_door_refused")
    assert "host_refused" in result["reason"]


# ── A refused review page ends the pass, its pages kept (review round 1) ──


def _kirkus_review_pages() -> list[str]:
    """The review pages a first pass over the fixtures requests, in order."""
    from tests.test_kirkus_listing import collected

    _collection, requested, _pauses = collected()
    web_door.reset()
    return [url for url in requested if "/book-reviews/" in url]


def _door_refusing_one_review_page(monkeypatch: pytest.MonkeyPatch, refused_url: str) -> list[str]:
    """A door whose Kirkus entry allows the listing and every review page but *refused_url*; returns what it sent."""
    from tests.test_kirkus_listing import site

    refused_path = refused_url.removeprefix("https://www.kirkusreviews.com")
    policy = parse_policy(
        {
            "format_version": 1,
            "entries": [
                {
                    "id": "kirkus",
                    "domains": ["kirkusreviews.com"],
                    "access": "allowed",
                    "allowed_paths": ["/discover-books/nonfiction", f"(?!{refused_path}$)/book-reviews/.+"],
                    "min_delay_seconds": 10,
                    "basis": "a test's entry that refuses one review page",
                }
            ],
        }
    )
    door = web_door.WebDoor(policy)
    monkeypatch.setattr(web_door, "committed_door", lambda: door)
    fixture, sent, _pauses = site()

    def transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
        answer = fixture(request.full_url)
        return _Response(request.full_url, answer["body"])

    monkeypatch.setattr(web_door, "transport", transport)
    return sent


def test_a_review_page_the_door_refuses_ends_the_pass_partial_and_keeps_the_pages_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    first, second, third = _kirkus_review_pages()[:3]
    sent = _door_refusing_one_review_page(monkeypatch, third)

    report = step.weekly_stage(_pass_config(tmp_path), tmp_path / "run", REFERENCE, pause=moving_pause)

    assert (report["status"], report["stop_reason"]) == ("partial", "kirkus_web_door_refused")
    assert (report["web_door_reason_code"], report["host_policy_entry"]) == ("path_not_allowed", "kirkus")
    assert report["review_pages_opened_this_pass"] == 2
    assert third not in sent and sent[-2:] == [first, second]
    written = json.loads((tmp_path / "state" / "kirkus-collection.json").read_text())
    opened = [row["review_url"] for row in written["rows"] if row["page_fetched_date"]]
    assert opened == [first, second]
    assert written["stop_reason"] == "kirkus_web_door_refused"
    attempt = json.loads((tmp_path / "state" / "kirkus-collection-attempt.json").read_text())
    assert attempt == {
        "attempted_date": REFERENCE.isoformat(),
        "status": "partial",
        "reason_code": "kirkus_web_door_refused",
        "web_door_reason_code": "path_not_allowed",
        "host_policy_entry": "kirkus",
    }
    assert kirkus_listing.read_attempt(tmp_path / "state" / "kirkus-collection-attempt.json")["status"] == "partial"


def test_a_kirkus_probe_whose_review_page_the_door_refuses_keeps_the_pass_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pacing_clock: PacingClock
) -> None:
    third = _kirkus_review_pages()[2]
    sent = _door_refusing_one_review_page(monkeypatch, third)
    monkeypatch.setattr(kirkus_listing, "default_pause", moving_pause)
    monkeypatch.setattr(probe, "date", _clock(REFERENCE))

    result = _probe(tmp_path, SOURCE_URL, contract_families=[FAMILY], contract_metadata=[SOURCE])

    # The pass validated as a partial one, so the probe judged what it read by the partial-pass rule,
    # rather than failing its evidence (kirkus_evidence_identity).
    assert (result["outcome"], result["reason_code"]) == ("reject", "kirkus_partial_collection")
    assert third not in sent and len([url for url in sent if "/book-reviews/" in url]) == 2


# ── Capture's door path outside a page run (review round 1) ──────────────


class _JsonClock:
    """A virtual clock the pacing gate and the capture deadline share; waits move it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def wait(self, seconds: float) -> None:
        self.now += seconds


def test_a_json_file_request_takes_its_socket_timeout_after_the_doors_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    from autoscout import host_pacing
    from autoscout import json_book_list
    from autoscout.capture_deadline import CAPTURE_DEADLINE_KEY
    from autoscout.capture_deadline import CaptureDeadline
    from tests.test_json_book_list import INDEX_URL
    from tests.test_json_book_list import SOURCE as JSON_SOURCE

    clock = _JsonClock()
    monkeypatch.setattr(host_pacing, "clock", clock)
    monkeypatch.setattr(list_page_run, "default_pause", clock.wait)
    monkeypatch.setattr(json_book_list, "default_pause", clock.wait)
    timeouts: list[tuple[float, float]] = []

    def transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
        timeouts.append((clock(), timeout))
        raise _refusal(request.full_url)  # one request is enough; the refusal ends the capture by name

    monkeypatch.setattr(web_door, "transport", transport)
    # Another collector's request to the host has just finished and declared 8 seconds.
    with web_door.admit(INDEX_URL, 8, owner=object(), wait=clock.wait):
        pass
    source = {**JSON_SOURCE, "timeout_seconds": 10}
    source[CAPTURE_DEADLINE_KEY] = CaptureDeadline.starting_at(clock(), 15, clock, stage_expires_at=clock() + 900)

    with pytest.raises(CollectorRunError) as raised:
        fetch_agent_source_page(Path("."), Path("."), source, reference_date=REFERENCE)

    # Sent after the 8-second wait, with the 7 seconds the source had left, not the 10 it had before the wait.
    assert timeouts == [(1008.0, 7.0)]
    # A refused file request outside a page run has a status of its own, without "list_page".
    assert raised.value.debug_metadata["safe_failure_status"] == "web_door_refused"
    assert raised.value.debug_metadata["web_door_reason_code"] == "host_refused"

"""Pass discipline for the Amazon Best Sellers list pass (#1320).

Every test enters at the page-fetch function or the command, with the
recorded list pages of #1319, an injected date, UTC clock, monotonic clock
and pause, and asserts on the pass outcome, the history's answers, the raw
pages on disk or the command's output. Nothing is requested from Amazon.
"""

from __future__ import annotations

import fcntl
import gzip
import html
import http.client
import io
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC
from datetime import date
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest

from autoscout import amazon_list_history
from autoscout import amazon_list_pass
from autoscout.amazon_list_history import HISTORY_DIR_ENV
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import HistoryError
from autoscout.amazon_list_history import ListStatus
from autoscout.amazon_list_history import PassRecord
from autoscout.amazon_list_history import history_dir
from autoscout.amazon_list_history import open_history
from autoscout.amazon_list_pass import AmazonListsConfigError
from autoscout.amazon_list_pass import PassSettings
from autoscout.amazon_list_pass import collect_amazon_lists_command
from autoscout.amazon_list_pass import load_settings
from autoscout.amazon_list_pass import run_pass
from autoscout.amazon_list_pass import settings_from_mapping
from autoscout.code_gate import AMAZON_SKIPPED_UNCHECKED_LINE
from autoscout.host_policy import Cap
from autoscout.host_policy import HostPolicy
from autoscout.host_policy import committed_policy
from autoscout.operator_notice import failure_line
from autoscout.pass_lock import pass_lock_held
from autoscout.repository_root import repository_root
from tests.amazon_door import door_fetcher
from tests.pacing_clock import moving_pause

# The pass's pause moves the Web Door's pacing clock, as time passes in production (#1390).
pytestmark = pytest.mark.usefixtures("pacing_clock")

FIXTURES_1319 = Path(__file__).parent / "fixtures" / "issue-1319-amazon-best-sellers"
FIXTURES = Path(__file__).parent / "fixtures" / "issue-1320-amazon-pass-discipline"
PAGE_1 = (FIXTURES_1319 / "biographies-page-1.html").read_text(encoding="utf-8")
PAGE_2 = (FIXTURES_1319 / "biographies-page-2.html").read_text(encoding="utf-8")
BOT_CHECK = (FIXTURES_1319 / "refusal-bot-check.html").read_text(encoding="utf-8")
SHIPPED_CONFIG = repository_root() / "configs" / "amazon-best-sellers.json"

SUNDAY = date(2026, 11, 29)
MONDAY = date(2026, 11, 30)
TUESDAY = date(2026, 12, 1)
WEDNESDAY = date(2026, 12, 2)
CAPTURED = datetime(2026, 12, 2, 22, 40, 5, tzinfo=UTC)
TEMPLATE = "https://www.amazon.com/best-sellers-books-Amazon/zgbs/books/{category}/ref=zg_bs_pg_{page}_books?pg={page}"


def _list(list_id: str, category: int, weekday: str = "wednesday") -> dict[str, Any]:
    return {
        "list_id": list_id,
        "marketplace": "amazon.com",
        "category_number": category,
        "display_name": "Biographies & Memoirs",
        "heading": "Biographies",
        "weekday": weekday,
    }


def _raw_settings(
    *lists: dict[str, Any], allowance: float = 900, lists_per_pass: int = 2, max_requests: Any = 4
) -> dict[str, Any]:
    return {
        "pause_seconds": 90,
        "request_timeout_seconds": 30,
        "pass_allowance_seconds": allowance,
        "lists_per_pass": lists_per_pass,
        "max_requests_per_pass": max_requests,
        "user_agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36",
        "marketplaces": {"amazon.com": {"page_url_template": TEMPLATE, "accept_language": "en-US,en;q=0.9"}},
        "lists": list(lists),
    }


def _settings(*lists: dict[str, Any], **kwargs: Any) -> PassSettings:
    return settings_from_mapping(_raw_settings(*lists, **kwargs))


def _amazon_cap_raised_to(requests: int) -> HostPolicy:
    """The committed Host Policy with the Amazon entry's cap raised to *requests* in its window."""
    entries = committed_policy().entries
    return HostPolicy(
        tuple(
            replace(entry, cap=Cap(requests, entry.cap.window_seconds))
            if entry.id == "amazon" and entry.cap is not None
            else entry
            for entry in entries
        )
    )


class Clock:
    """The monotonic clock of the pass: a pause and a request each move it on."""

    def __init__(self, request_seconds: float = 10) -> None:
        self.now = 1000.0
        self.request_seconds = request_seconds

    def __call__(self) -> float:
        return self.now


class Site:
    """The page-fetch function: serves each page's answers in turn (the last one again) and logs every event."""

    def __init__(self, settings: PassSettings, clock: Clock | None = None) -> None:
        self.settings = settings
        self.clock = clock or Clock()
        self.answers: dict[str, list[Mapping[str, Any]]] = {}
        self.calls: list[str] = []
        self.allowances: list[float] = []
        self.events: list[Any] = []

    def serve(self, list_id: str, *pages: str | Mapping[str, Any] | list[str | Mapping[str, Any]]) -> Site:
        listing = next(listing for listing in self.settings.lists if listing.list_id == list_id)
        for number, page in enumerate(pages, start=1):
            url = self.settings.page_url(listing, number)
            self.answers[url] = [self._answer(url, one) for one in (page if isinstance(page, list) else [page])]
        return self

    @staticmethod
    def _answer(url: str, page: str | Mapping[str, Any]) -> Mapping[str, Any]:
        response = {"body": page} if isinstance(page, str) else dict(page)
        return {"status": 200, "truncated": False, "resolved_url": url, "recovered_text": "", **response}

    def __call__(self, url: str, allowance_seconds: float) -> Mapping[str, Any]:
        self.calls.append(url)
        self.allowances.append(allowance_seconds)
        self.events.append("request")
        self.clock.now += self.clock.request_seconds
        assert url in self.answers, f"unexpected request {url}"
        queue = self.answers[url]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def pause(self, seconds: float) -> None:
        self.events.append(seconds)
        self.clock.now += seconds
        # The Web Door measures the Amazon entry's delay on the pacing clock: the pause moves it too (#1390).
        moving_pause(seconds)


def _pass(
    settings: PassSettings, site: Site, history: AmazonListHistory, today: date = WEDNESDAY, **kwargs: Any
) -> Any:
    return run_pass(
        settings,
        history,
        today=today,
        now=lambda: CAPTURED,
        fetch=site,
        pause=site.pause,
        monotonic=site.clock,
        **kwargs,
    )


@pytest.fixture
def history(tmp_path: Path) -> AmazonListHistory:
    return AmazonListHistory(tmp_path / "history" / "history.sqlite3")


def _url(settings: PassSettings, index: int, page: int) -> str:
    return settings.page_url(settings.lists[index], page)


# --- Refusal -------------------------------------------------------------------------------


def test_a_refusal_ends_the_pass_and_the_pass_record_names_every_list_not_read(history: AmazonListHistory) -> None:
    settings = _settings(_list("first", 2), _list("second", 77))
    site = Site(settings).serve("first", PAGE_1, {"status": 503, "body": BOT_CHECK}).serve("second", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1), _url(settings, 0, 2)]
    assert dict(outcome.failed) == {"first": "amazon_refused", "second": "amazon_refused"}
    assert not outcome.retry_used
    for list_id in ("first", "second"):
        assert history.list_status("amazon.com", list_id) == ListStatus("failed", "amazon_refused", WEDNESDAY, None)
    assert history.last_pass() == PassRecord(WEDNESDAY, False, "2026-12-02T22:40:05Z", "2026-12-02T22:40:05Z")


# --- One retry a pass ----------------------------------------------------------------------

TRANSIENT = {
    "a 503": ({"status": 503, "body": "<html>Service Unavailable</html>" * 2000}, "amazon_http"),
    "a 500 with no body": ({"status": 500, "body": ""}, "amazon_http"),
    "no answer": ({"status": None, "body": ""}, "amazon_http"),
    "a cut-off body": ({"body": PAGE_1[: len(PAGE_1) // 2], "truncated": True}, "amazon_truncated"),
}


@pytest.mark.parametrize("case", TRANSIENT, ids=list(TRANSIENT))
def test_a_transient_failure_is_requested_once_more_after_the_pause_and_the_page_stored(
    case: str, history: AmazonListHistory
) -> None:
    transient, _ = TRANSIENT[case]
    settings = _settings(_list("a", 2))
    site = Site(settings).serve("a", [transient, PAGE_1], PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1), _url(settings, 0, 1), _url(settings, 0, 2)]
    assert site.events == ["request", 90, "request", 90, "request"]
    assert list(outcome.stored) == ["a"] and outcome.retry_used
    assert outcome.counts()["retry_used"] == 1
    snapshot = history.snapshot("amazon.com", "a", WEDNESDAY)
    assert snapshot is not None and len(snapshot.positions) == 100


@pytest.mark.parametrize("case", TRANSIENT, ids=list(TRANSIENT))
def test_a_second_transient_failure_fails_that_list_alone(case: str, history: AmazonListHistory) -> None:
    transient, reason_code = TRANSIENT[case]
    settings = _settings(_list("broken", 2), _list("healthy", 77))
    # On page 1: the failure and its retry are two requests, so the other list's two pages still fit the 4 a pass.
    site = Site(settings).serve("broken", [transient, transient], PAGE_2).serve("healthy", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls.count(_url(settings, 0, 1)) == 2
    assert dict(outcome.failed) == {"broken": reason_code}
    assert list(outcome.stored) == ["healthy"]
    assert history.newest_snapshot_date("amazon.com", "broken") is None
    assert history.list_status("amazon.com", "broken") == ListStatus("failed", reason_code, WEDNESDAY, None)


def test_the_retry_is_used_once_a_pass_and_a_later_transient_failure_fails_without_one(
    history: AmazonListHistory,
) -> None:
    settings = _settings(_list("first", 2), _list("second", 77))
    no_answer = {"status": None, "body": ""}
    site = Site(settings).serve("first", [no_answer, PAGE_1], PAGE_2).serve("second", [no_answer, PAGE_1], PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls.count(_url(settings, 0, 1)) == 2
    assert site.calls.count(_url(settings, 1, 1)) == 1
    assert _url(settings, 1, 2) not in site.calls
    assert list(outcome.stored) == ["first"]
    assert dict(outcome.failed) == {"second": "amazon_http"}


NOT_RETRIED = {
    "a refusal": ({"body": BOT_CHECK}, "amazon_refused"),
    "a refusal with a 503": ({"status": 503, "body": BOT_CHECK}, "amazon_refused"),
    "a 404": ({"status": 404, "body": ""}, "amazon_http"),
    "a 403": ({"status": 403, "body": "<html>Forbidden</html>" * 2000}, "amazon_http"),
    "a redirect": ({"status": 200, "resolved_url": "https://www.amazon.com/", "body": PAGE_1}, "amazon_http"),
    "another heading": (PAGE_1.replace("Biographies</h1>", "History</h1>"), "amazon_wrong_heading"),
    "a complete empty page": ({"body": ""}, "amazon_malformed"),
}


@pytest.mark.parametrize("case", NOT_RETRIED, ids=list(NOT_RETRIED))
def test_a_refusal_a_4xx_a_redirect_or_a_parse_failure_is_never_retried(case: str, history: AmazonListHistory) -> None:
    answer, reason_code = NOT_RETRIED[case]
    settings = _settings(_list("a", 2))
    site = Site(settings).serve("a", [answer, PAGE_1], PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1)]
    assert dict(outcome.failed) == {"a": reason_code}
    assert not outcome.retry_used


def test_a_refusal_on_the_retry_ends_the_pass(history: AmazonListHistory) -> None:
    settings = _settings(_list("first", 2), _list("second", 77))
    site = Site(settings).serve("first", [{"status": 502, "body": ""}, BOT_CHECK]).serve("second", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1)] * 2
    assert dict(outcome.failed) == {"first": "amazon_refused", "second": "amazon_refused"}


ABANDONED = {"status": None, "body": "", "abandoned": True}


@pytest.mark.parametrize("page", [1, 2])
def test_an_abandoned_request_is_never_retried_and_ends_the_pass(page: int, history: AmazonListHistory) -> None:
    settings = _settings(_list("first", 2), _list("second", 77))
    pages: list[Any] = [PAGE_1, PAGE_2]
    pages[page - 1] = [ABANDONED, pages[page - 1]]
    site = Site(settings).serve("first", *pages).serve("second", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, number) for number in range(1, page + 1)]
    assert dict(outcome.failed) == {"first": "amazon_request_abandoned", "second": "amazon_request_abandoned"}
    assert not outcome.retry_used
    for list_id in ("first", "second"):
        assert history.list_status("amazon.com", list_id) == ListStatus(
            "failed", "amazon_request_abandoned", WEDNESDAY, None
        )


def test_a_retry_there_is_no_time_for_is_not_counted_and_the_list_fails_on_the_allowance(
    history: AmazonListHistory,
) -> None:
    # The first request takes 10 s of 100, which leaves no room for the 90 s pause and a request.
    settings = _settings(_list("a", 2), allowance=100)
    site = Site(settings).serve("a", [{"status": None, "body": ""}, PAGE_1], PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1)]
    assert dict(outcome.failed) == {"a": "amazon_time_budget"}
    assert not outcome.retry_used
    assert outcome.counts()["retry_used"] == 0


# --- The time allowance --------------------------------------------------------------------


def test_the_time_allowance_stops_the_pass_between_lists_and_keeps_the_stored_list(
    history: AmazonListHistory,
) -> None:
    # Two requests of 10 s and one pause of 90 s leave 90 s of 200: no room for a 90 s pause and a request.
    settings = _settings(_list("first", 2), _list("second", 77), allowance=200)
    site = Site(settings).serve("first", PAGE_1, PAGE_2).serve("second", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1), _url(settings, 0, 2)]
    assert site.events == ["request", 90, "request"]
    assert list(outcome.stored) == ["first"]
    assert dict(outcome.failed) == {"second": "amazon_time_budget"}
    assert outcome.counts()["lists_failed"] == {"amazon_time_budget": 1}
    assert history.newest_snapshot_date("amazon.com", "first") == WEDNESDAY
    assert history.list_status("amazon.com", "second") == ListStatus("failed", "amazon_time_budget", WEDNESDAY, None)


def test_the_time_allowance_inside_a_list_fails_it_and_stores_nothing_of_it(history: AmazonListHistory) -> None:
    settings = _settings(_list("first", 2), _list("second", 77), allowance=100)
    site = Site(settings).serve("first", PAGE_1, PAGE_2).serve("second", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1)]
    assert dict(outcome.failed) == {"first": "amazon_time_budget", "second": "amazon_time_budget"}
    assert history.newest_snapshot_date("amazon.com", "first") is None


def test_each_request_is_given_the_time_the_pass_has_left(history: AmazonListHistory) -> None:
    settings = _settings(_list("a", 2), allowance=500)
    site = Site(settings).serve("a", PAGE_1, PAGE_2)

    _pass(settings, site, history)

    assert site.allowances == [500, 400]


# --- The request cap -----------------------------------------------------------------------


def _one_page_category() -> str:
    """Page 1 of a category that ends on it: 40 positions and no link to page 2, so no page 2 is requested."""
    recs = re.compile(r'data-client-recs-list="([^"]*)"')
    match = recs.search(PAGE_1)
    assert match is not None
    entries = json.loads(html.unescape(match.group(1)))[:40]
    attribute = html.escape(json.dumps(entries, separators=(",", ":")), quote=True)
    body = recs.sub(lambda _: f'data-client-recs-list="{attribute}"', PAGE_1, count=1)
    nav = re.search(r'<nav aria-label="pagination".*?</nav>', body, re.DOTALL)
    assert nav is not None
    page_1_only = re.sub(r'<li aria-label="Page 2".*?</li>|<li class="a-last">.*?</li>', "", nav.group(0))
    assert "pg=2" not in page_1_only
    return body.replace(nav.group(0), page_1_only, 1)


PASS_FORMS = {
    "manual": {},
    "manual with --list": {"list_ids": ("a", "b", "c")},
    "scheduled": {"scheduled": True},
}


@pytest.mark.parametrize("form", PASS_FORMS, ids=list(PASS_FORMS))
def test_a_pass_sends_at_most_four_requests_and_the_list_past_them_fails_on_the_cap(
    form: str, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2), _list("b", 77), _list("c", 78), lists_per_pass=3)
    site = Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", PAGE_1, PAGE_2).serve("c", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history, **PASS_FORMS[form])

    assert site.calls == [_url(settings, index, page) for index in (0, 1) for page in (1, 2)]
    # No pause is taken before a request the cap does not let through.
    assert site.events == ["request", 90, "request", 90, "request", 90, "request"]
    assert list(outcome.stored) == ["a", "b"]
    assert dict(outcome.failed) == {"c": "amazon_request_cap"}
    assert outcome.counts()["lists_failed"] == {"amazon_request_cap": 1}
    assert history.list_status("amazon.com", "c") == ListStatus("failed", "amazon_request_cap", WEDNESDAY, None)


def test_a_list_read_in_part_when_the_cap_is_reached_fails_on_the_cap_and_stores_nothing_of_it(
    history: AmazonListHistory,
) -> None:
    settings = _settings(_list("a", 2), _list("b", 77), _list("c", 78), lists_per_pass=3, max_requests=3)
    site = Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", PAGE_1, PAGE_2).serve("c", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1), _url(settings, 0, 2), _url(settings, 1, 1)]
    assert list(outcome.stored) == ["a"]
    assert dict(outcome.failed) == {"b": "amazon_request_cap", "c": "amazon_request_cap"}
    assert history.newest_snapshot_date("amazon.com", "b") is None


@pytest.mark.parametrize("case", TRANSIENT, ids=list(TRANSIENT))
def test_a_transient_failure_on_the_fourth_request_is_not_retried_and_keeps_its_reason(
    case: str, history: AmazonListHistory
) -> None:
    transient, reason_code = TRANSIENT[case]
    settings = _settings(_list("a", 2), _list("b", 77))
    site = Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", PAGE_1, [transient, PAGE_2])

    outcome = _pass(settings, site, history)

    assert len(site.calls) == 4
    assert site.calls[-1] == _url(settings, 1, 2)
    assert site.events == ["request", 90, "request", 90, "request", 90, "request"]
    assert list(outcome.stored) == ["a"]
    assert dict(outcome.failed) == {"b": reason_code}
    assert not outcome.retry_used
    assert history.list_status("amazon.com", "b") == ListStatus("failed", reason_code, WEDNESDAY, None)


def test_a_retry_with_a_request_left_under_the_cap_is_sent_and_the_pass_stops_at_the_cap(
    history: AmazonListHistory,
) -> None:
    settings = _settings(_list("one-page", 2), _list("b", 77), _list("c", 78), lists_per_pass=3)
    site = (
        Site(settings)
        .serve("one-page", [{"status": 503, "body": ""}, _one_page_category()])
        .serve("b", PAGE_1, PAGE_2)
        .serve("c", PAGE_1, PAGE_2)
    )

    outcome = _pass(settings, site, history)

    assert site.calls == [_url(settings, 0, 1), _url(settings, 0, 1), _url(settings, 1, 1), _url(settings, 1, 2)]
    assert outcome.retry_used
    assert list(outcome.stored) == ["one-page", "b"]
    assert dict(outcome.failed) == {"c": "amazon_request_cap"}


class _Answer:
    """A response of *body* with the status 200."""

    def __init__(self, body: bytes, url: str) -> None:
        self._body = body
        self.status = 200
        self.headers = {"Content-Type": "text/html; charset=UTF-8"}
        self._url = url

    def read(self, size: int | None = -1) -> bytes:
        body, self._body = self._body, b""
        return body

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


@pytest.mark.parametrize(
    ("allowance", "timeout"), [(None, 30), (7.5, 7.5), (0.2, 1.0), (300, 30)], ids=["none", "short", "floor", "long"]
)
def test_the_request_timeout_is_capped_at_the_time_left_and_never_under_a_second(
    allowance: float | None, timeout: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(_list("a", 2))
    url = _url(settings, 0, 1)
    timeouts: list[float] = []

    def opener(request: Any, *, timeout: float) -> _Answer:
        timeouts.append(timeout)
        return _Answer(PAGE_1.encode("utf-8"), request.full_url)

    fetch = door_fetcher(monkeypatch, settings, opener)
    answer = fetch(url) if allowance is None else fetch(url, allowance)

    assert timeouts == [timeout]
    assert answer["status"] == 200 and answer["body"] == PAGE_1


def test_a_request_that_never_answers_is_given_up_after_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(amazon_list_pass, "ABANDON_GRACE_SECONDS", 0.1)
    settings = _settings(_list("a", 2))
    release = threading.Event()

    def stalled(request: Any, *, timeout: float) -> Any:
        release.wait(10)
        raise TimeoutError

    started = time.monotonic()
    answer = door_fetcher(monkeypatch, settings, stalled)(_url(settings, 0, 1), 1.0)
    took = time.monotonic() - started
    release.set()

    assert answer["status"] is None and answer["abandoned"] is True and answer["body"] == ""
    assert 1.0 <= took < 5


@pytest.mark.parametrize("error", [TimeoutError("timed out"), ConnectionResetError("reset")], ids=["timeout", "reset"])
def test_a_request_that_ends_with_no_answer_by_itself_is_not_abandoned(
    error: OSError, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(_list("a", 2))

    def failing(request: Any, *, timeout: float) -> Any:
        raise error

    answer = door_fetcher(monkeypatch, settings, failing)(_url(settings, 0, 1), 30.0)

    assert answer["status"] is None and answer["abandoned"] is False


class _CutAnswer:
    """An uncompressed answer that sends *slices*, then ends its read with *error*, or stalls *stall* seconds."""

    def __init__(self, url: str, slices: list[bytes], error: BaseException | None, *, stall: float = 0.0) -> None:
        self.status = 200
        self.headers = {"Content-Type": "text/html; charset=UTF-8"}
        self._url = url
        self._slices = list(slices)
        self._error = error
        self._stall = stall

    def read1(self, size: int = -1) -> bytes:
        if self._slices:
            return self._slices.pop(0)
        if self._error is not None:
            raise self._error
        time.sleep(self._stall)
        return b""

    def read(self, size: int | None = -1) -> bytes:
        return self.read1()

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> _CutAnswer:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class _CutBody(io.BytesIO):
    """The body of an HTTP error whose read the connection breaks off with the bot check's bytes."""

    def read1(self, size: int = -1) -> bytes:
        raise http.client.IncompleteRead(BOT_CHECK.encode("utf-8"))


BOT_CHECK_BYTES = BOT_CHECK.encode("utf-8")
CUT_REFUSALS = {
    "broken off": ([], http.client.IncompleteRead(BOT_CHECK_BYTES)),
    "broken off after a slice": ([BOT_CHECK_BYTES[:1000]], http.client.IncompleteRead(BOT_CHECK_BYTES[1000:])),
    "reset after a slice": ([BOT_CHECK_BYTES[:2000]], ConnectionResetError("reset")),
    "an HTTP 503 broken off": ([], None),
}


@pytest.mark.parametrize("case", CUT_REFUSALS, ids=list(CUT_REFUSALS))
def test_a_refusal_in_the_bytes_received_before_a_break_off_ends_the_pass(
    case: str, history: AmazonListHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    slices, error = CUT_REFUSALS[case]
    settings = _settings(_list("first", 2), _list("second", 77))
    sent: list[str] = []

    def opener(request: Any, *, timeout: float) -> _CutAnswer:
        sent.append(request.full_url)
        if case == "an HTTP 503 broken off":
            raise HTTPError(request.full_url, 503, "Service Unavailable", Message(), _CutBody(b""))
        return _CutAnswer(request.full_url, slices, error)

    outcome = run_pass(
        settings,
        history,
        today=WEDNESDAY,
        now=lambda: CAPTURED,
        fetch=door_fetcher(monkeypatch, settings, opener),
        pause=lambda _: None,
    )

    assert sent == [_url(settings, 0, 1)]
    assert dict(outcome.failed) == {"first": "amazon_refused", "second": "amazon_refused"}
    assert not outcome.retry_used
    assert history.newest_snapshot_date("amazon.com", "first") is None


# The request deadline the tests that wait one out give the fetcher, with the
# one-second floor lowered to it: the request still runs to its deadline on
# its own thread, only sooner (#1341). The floor itself is pinned above.
SHORT_DEADLINE = 0.05


def test_a_refusal_received_before_the_deadline_passed_ends_the_pass(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    monkeypatch.setattr(amazon_list_pass, "ABANDON_GRACE_SECONDS", 2.0)
    # A deadline shorter than the one-second floor, so the read outlasts it in a fraction of the time (#1341).
    monkeypatch.setattr(amazon_list_pass, "MIN_REQUEST_SECONDS", SHORT_DEADLINE)
    settings = _settings(_list("first", 2), _list("second", 77))
    sent: list[str] = []

    def opener(request: Any, *, timeout: float) -> _CutAnswer:
        sent.append(request.full_url)
        assert timeout == SHORT_DEADLINE
        return _CutAnswer(request.full_url, [BOT_CHECK_BYTES], None, stall=timeout + 0.2)

    outcome = run_pass(
        settings,
        history,
        today=WEDNESDAY,
        now=lambda: CAPTURED,
        fetch=lambda url, _: door_fetcher(monkeypatch, settings, opener)(url, SHORT_DEADLINE),
        pause=lambda _: None,
    )

    assert sent == [_url(settings, 0, 1)]
    assert dict(outcome.failed) == {"first": "amazon_refused", "second": "amazon_refused"}


class _StalledAnswer(_CutAnswer):
    """An uncompressed answer that sends *slices*, then stalls until *release* is set."""

    def __init__(self, url: str, slices: list[bytes], release: threading.Event) -> None:
        super().__init__(url, slices, None)
        self._release = release

    def read1(self, size: int = -1) -> bytes:
        if self._slices:
            return self._slices.pop(0)
        self._release.wait(10)
        return b""


ABANDONED_WITH_BYTES = {
    "a refusal": (BOT_CHECK_BYTES, "amazon_refused"),
    "part of a real page": (PAGE_1.encode("utf-8")[:60000], "amazon_request_abandoned"),
}


@pytest.mark.parametrize("case", ABANDONED_WITH_BYTES, ids=list(ABANDONED_WITH_BYTES))
def test_an_abandoned_request_keeps_the_bytes_it_received_as_a_raw_page_and_checks_them_for_a_refusal(
    case: str, monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    received, reason_code = ABANDONED_WITH_BYTES[case]
    monkeypatch.setattr(amazon_list_pass, "ABANDON_GRACE_SECONDS", 0.1)
    monkeypatch.setattr(amazon_list_pass, "MIN_REQUEST_SECONDS", SHORT_DEADLINE)
    settings = _settings(_list("first", 2), _list("second", 77))
    release = threading.Event()
    sent: list[str] = []

    def opener(request: Any, *, timeout: float) -> _StalledAnswer:
        sent.append(request.full_url)
        assert timeout == SHORT_DEADLINE
        return _StalledAnswer(request.full_url, [received], release)

    try:
        outcome = run_pass(
            settings,
            history,
            today=WEDNESDAY,
            now=lambda: CAPTURED,
            fetch=lambda url, _: door_fetcher(monkeypatch, settings, opener)(url, SHORT_DEADLINE),
            pause=lambda _: None,
        )
    finally:
        release.set()

    assert sent == [_url(settings, 0, 1)]
    assert dict(outcome.failed) == {"first": reason_code, "second": reason_code}
    assert not outcome.retry_used and not outcome.stored
    raw = _raw(history) / "2026-12-02" / "amazon.com"
    assert _files(raw) == ["first-p1-pass1.html"]
    assert (raw / "first-p1-pass1.html").read_text(encoding="utf-8") == received.decode("utf-8")


def test_a_real_page_broken_off_is_retried_and_its_partial_bytes_are_never_stored(
    history: AmazonListHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(_list("a", 2))
    whole = {_url(settings, 0, number): page.encode("utf-8") for number, page in ((1, PAGE_1), (2, PAGE_2))}
    sent: list[str] = []

    def opener(request: Any, *, timeout: float) -> _CutAnswer:
        sent.append(request.full_url)
        body = whole[request.full_url]
        if len(sent) == 1:
            return _CutAnswer(request.full_url, [], http.client.IncompleteRead(body[:60000]))
        return _CutAnswer(request.full_url, [body], None)

    outcome = run_pass(
        settings,
        history,
        today=WEDNESDAY,
        now=lambda: CAPTURED,
        fetch=door_fetcher(monkeypatch, settings, opener),
        pause=lambda _: None,
    )

    assert sent == [_url(settings, 0, 1), _url(settings, 0, 1), _url(settings, 0, 2)]
    assert list(outcome.stored) == ["a"] and outcome.retry_used
    snapshot = history.snapshot("amazon.com", "a", WEDNESDAY)
    assert snapshot is not None and len(snapshot.positions) == 100


class _ClosingBody(io.BytesIO):
    """The body of an HTTP error that logs when it is closed."""

    def __init__(self, body: bytes, events: list[str]) -> None:
        super().__init__(body)
        self._events = events

    def close(self) -> None:
        if not self.closed:
            self._events.append("closed")
        super().close()


@pytest.mark.parametrize("size", [0, amazon_list_pass.MAX_PAGE_BYTES + 10], ids=["read whole", "over the limit"])
def test_an_http_error_is_closed_before_the_retry_is_sent(
    size: int, history: AmazonListHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(_list("a", 2))
    whole = {_url(settings, 0, number): page.encode("utf-8") for number, page in ((1, PAGE_1), (2, PAGE_2))}
    events: list[str] = []

    def opener(request: Any, *, timeout: float) -> Any:
        events.append("request")
        if events.count("request") == 1:
            raise HTTPError(request.full_url, 503, "Service Unavailable", Message(), _ClosingBody(b"x" * size, events))
        return _CutAnswer(request.full_url, [whole[request.full_url]], None)

    outcome = run_pass(
        settings,
        history,
        today=WEDNESDAY,
        now=lambda: CAPTURED,
        fetch=door_fetcher(monkeypatch, settings, opener),
        pause=lambda _: None,
    )

    assert list(outcome.stored) == ["a"] and outcome.retry_used
    assert events == ["request", "closed", "request", "request"]


def test_a_body_that_cannot_be_decoded_fails_and_its_received_bytes_are_kept_as_the_raw_page(
    history: AmazonListHistory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(_list("a", 2))
    compressed = bytearray(gzip.compress(PAGE_1.encode("utf-8")))
    compressed[-8] ^= 0xFF  # the checksum no longer matches
    received = bytes(compressed)

    def opener(request: Any, *, timeout: float) -> _CutAnswer:
        answer = _CutAnswer(request.full_url, [received], None)
        answer.headers = {"Content-Type": "text/html; charset=UTF-8", "Content-Encoding": "gzip"}
        return answer

    outcome = run_pass(
        settings,
        history,
        today=WEDNESDAY,
        now=lambda: CAPTURED,
        fetch=door_fetcher(monkeypatch, settings, opener),
        pause=lambda _: None,
    )

    assert dict(outcome.failed) == {"a": "amazon_truncated"} and not outcome.stored
    raw = _raw(history) / "2026-12-02" / "amazon.com"
    assert _files(raw) == ["a-p1-pass1-retry.html", "a-p1-pass1.html"]
    assert (raw / "a-p1-pass1.html").read_bytes() == received
    assert (outcome.raw_pages_written, outcome.raw_pages_not_written) == (2, 0)


# --- The pass record -----------------------------------------------------------------------


def test_the_pass_is_recorded_as_it_starts_with_each_list_and_its_end(history: AmazonListHistory) -> None:
    settings = _settings(_list("good", 2), _list("bad", 77))
    site = Site(settings).serve("good", PAGE_1, PAGE_2).serve("bad", PAGE_1.replace("Biographies</h1>", "X</h1>"))
    seen_during_the_pass: list[Any] = []
    serve = site.__call__

    def fetch(url: str, allowance_seconds: float) -> Mapping[str, Any]:
        reader = AmazonListHistory(history.path)
        seen_during_the_pass.append((reader.pass_started_on(WEDNESDAY), reader.last_pass()))
        return serve(url, allowance_seconds)

    clock = iter(datetime(2026, 12, 2, 22, 40, second, tzinfo=UTC) for second in range(60))
    run_pass(
        settings, history, today=WEDNESDAY, now=lambda: next(clock), fetch=fetch, pause=site.pause, monotonic=site.clock
    )

    assert seen_during_the_pass[0] == (True, PassRecord(WEDNESDAY, False, "2026-12-02T22:40:00Z", None))
    assert history.last_pass() == PassRecord(WEDNESDAY, False, "2026-12-02T22:40:00Z", "2026-12-02T22:40:03Z")
    assert history.list_status("amazon.com", "good") == ListStatus("stored", None, WEDNESDAY, WEDNESDAY)
    assert history.list_status("amazon.com", "bad") == ListStatus("failed", "amazon_wrong_heading", WEDNESDAY, None)
    assert history.list_status("amazon.com", "never") == ListStatus(None, None, None, None)
    assert not history.pass_started_on(TUESDAY)


def test_the_pass_record_stays_when_the_pass_raises_mid_way(history: AmazonListHistory) -> None:
    settings = _settings(_list("a", 2), _list("b", 77))
    site = Site(settings).serve("a", PAGE_1, PAGE_2)

    def fetch(url: str, allowance_seconds: float) -> Mapping[str, Any]:
        if url == _url(settings, 1, 1):
            raise RuntimeError("the machine went away")
        return site(url, allowance_seconds)

    with pytest.raises(RuntimeError):
        run_pass(settings, history, today=WEDNESDAY, now=lambda: CAPTURED, fetch=fetch, pause=lambda _: None)

    assert history.pass_started_on(WEDNESDAY)
    record = history.last_pass()
    assert record is not None and record.pass_date == WEDNESDAY
    assert history.list_status("amazon.com", "a") == ListStatus("stored", None, WEDNESDAY, WEDNESDAY)
    assert history.list_status("amazon.com", "b").last_outcome is None


def test_the_last_outcome_is_the_newest_pass_and_the_last_good_snapshot_its_newest_date(
    history: AmazonListHistory,
) -> None:
    settings = _settings(_list("a", 2, weekday="tuesday"))
    _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history, today=date(2026, 11, 24))
    _pass(settings, Site(settings).serve("a", {"status": 404, "body": ""}), history, today=TUESDAY)

    assert history.list_status("amazon.com", "a") == ListStatus("failed", "amazon_http", TUESDAY, date(2026, 11, 24))
    _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history, today=WEDNESDAY)
    assert history.list_status("amazon.com", "a") == ListStatus("stored", None, WEDNESDAY, WEDNESDAY)


def test_the_last_outcome_and_the_last_good_snapshot_describe_one_state_of_the_history(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2))
    _pass(settings, Site(settings).serve("a", {"status": 404, "body": ""}), history, today=TUESDAY)
    connect = sqlite3.connect
    landed: list[bool] = []

    def another_pass_stores_the_list(statement: str) -> None:
        # Another pass stores the list just as the newest snapshot date is read.
        if "MAX(snapshot_date)" in statement and not landed:
            landed.append(True)
            _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), AmazonListHistory(history.path))

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, **kwargs)
        if not landed:
            connection.set_trace_callback(another_pass_stores_the_list)
        return connection

    monkeypatch.setattr(amazon_list_history.sqlite3, "connect", traced)
    status = history.list_status("amazon.com", "a")

    assert landed
    assert status in {
        ListStatus("failed", "amazon_http", TUESDAY, None),
        ListStatus("stored", None, WEDNESDAY, WEDNESDAY),
    }


def test_a_pass_with_nothing_missing_is_no_pass(history: AmazonListHistory) -> None:
    settings = _settings(_list("a", 2))
    _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history, today=TUESDAY)
    first = history.last_pass()

    outcome = _pass(settings, Site(settings), history, today=TUESDAY)

    assert outcome.nothing_missing
    assert history.last_pass() == first


def test_a_version_1_history_is_migrated_and_keeps_its_snapshots(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    shutil.copyfile(FIXTURES / "history-v1.sqlite3", path)

    history = AmazonListHistory(path)

    kept = history.snapshot("amazon.com", "biographies-memoirs", date(2026, 11, 25))
    assert kept is not None and [position.identifier for position in kept.positions] == ["0593593804", "B0DXXXXXXX"]
    assert history.last_pass() is None
    assert history.list_status("amazon.com", "biographies-memoirs") == ListStatus(None, None, None, date(2026, 11, 25))
    settings = _settings(_list("biographies-memoirs", 2))
    _pass(settings, Site(settings).serve("biographies-memoirs", PAGE_1, PAGE_2), history)
    reopened = AmazonListHistory(path)
    assert reopened.list_status("amazon.com", "biographies-memoirs") == ListStatus("stored", None, WEDNESDAY, WEDNESDAY)
    assert reopened.snapshot("amazon.com", "biographies-memoirs", date(2026, 11, 25)) == kept


def test_a_history_of_an_unknown_schema_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "history.sqlite3"
    shutil.copyfile(FIXTURES / "history-v1.sqlite3", path)
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 7")

    with pytest.raises(HistoryError) as refused:
        AmazonListHistory(path)

    assert refused.value.reason_code == "amazon_history_schema"


def test_a_reader_of_a_current_history_does_not_wait_on_a_pass_writing_it(history: AmazonListHistory) -> None:
    writer = sqlite3.connect(history.path, isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO passes (pass_date, started_at_utc, scheduled) VALUES ('2026-12-02', 'x', 0)")
        started = time.monotonic()

        reader = AmazonListHistory(history.path)
        status = reader.list_status("amazon.com", "a")
        last = reader.last_pass()

        took = time.monotonic() - started
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert status == ListStatus(None, None, None, None) and last is None
    assert took < 1


# --- Raw pages -----------------------------------------------------------------------------


def _raw(history: AmazonListHistory) -> Path:
    return history.path.parent / "raw"


def _files(directory: Path) -> list[str]:
    return sorted(str(path.relative_to(directory)) for path in directory.rglob("*") if path.is_file())


def test_every_body_received_is_kept_as_a_raw_page_and_an_empty_body_is_not(history: AmazonListHistory) -> None:
    # Five requests: the cap is raised for this test only, so every kind of body is received in one pass.
    # The Host Policy's Amazon cap is raised with it, or the configuration is refused (#1390).
    settings = settings_from_mapping(
        _raw_settings(_list("a", 2), _list("b", 77), _list("c", 78), lists_per_pass=3, max_requests=5),
        policy=_amazon_cap_raised_to(5),
    )
    cut = {"body": PAGE_1[:30000], "truncated": True}
    site = (
        Site(settings)
        .serve("a", [cut, PAGE_1], PAGE_2)
        .serve("b", {"status": 404, "body": ""})
        .serve("c", {"status": 503, "body": BOT_CHECK})
    )

    outcome = _pass(settings, site, history)

    assert _files(_raw(history)) == [
        "2026-12-02/amazon.com/a-p1-pass1-retry.html",
        "2026-12-02/amazon.com/a-p1-pass1.html",
        "2026-12-02/amazon.com/a-p2-pass1.html",
        "2026-12-02/amazon.com/c-p1-pass1.html",
    ]
    raw = _raw(history) / "2026-12-02" / "amazon.com"
    assert (raw / "a-p1-pass1.html").read_text(encoding="utf-8") == PAGE_1[:30000]
    assert (raw / "a-p1-pass1-retry.html").read_text(encoding="utf-8") == PAGE_1
    assert (raw / "c-p1-pass1.html").read_text(encoding="utf-8") == BOT_CHECK
    assert (outcome.raw_pages_written, outcome.raw_pages_not_written) == (4, 0)


def test_raw_folders_more_than_seven_days_old_are_removed_by_the_pass(history: AmazonListHistory) -> None:
    raw = _raw(history)
    for name in ("2026-11-23", "2026-11-24", "2026-11-25", "2026-12-01", "notes"):
        (raw / name / "amazon.com").mkdir(parents=True)
        (raw / name / "amazon.com" / "x-p1.html").write_text("x", encoding="utf-8")
    settings = _settings(_list("a", 2))

    _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history)

    assert sorted(path.name for path in raw.iterdir()) == ["2026-11-25", "2026-12-01", "2026-12-02", "notes"]


def test_a_later_pass_on_the_same_date_keeps_the_raw_pages_of_the_earlier_one(history: AmazonListHistory) -> None:
    settings = _settings(_list("a", 2))
    _pass(settings, Site(settings).serve("a", {"body": BOT_CHECK}), history)

    _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history)

    raw = _raw(history) / "2026-12-02" / "amazon.com"
    assert _files(raw) == ["a-p1-pass1.html", "a-p1-pass2.html", "a-p2-pass2.html"]
    assert (raw / "a-p1-pass1.html").read_text(encoding="utf-8") == BOT_CHECK
    assert (raw / "a-p1-pass2.html").read_text(encoding="utf-8") == PAGE_1


def test_a_raw_page_that_cannot_be_written_does_not_fail_the_pass(history: AmazonListHistory) -> None:
    _raw(history).write_text("a file where the folder goes", encoding="utf-8")
    settings = _settings(_list("a", 2))

    outcome = _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history)

    assert list(outcome.stored) == ["a"]
    assert (outcome.raw_pages_written, outcome.raw_pages_not_written) == (0, 2)


def test_a_raw_folder_linked_into_the_checkout_is_not_written(history: AmazonListHistory) -> None:
    inside = repository_root() / "data" / "amazon-raw-issue-1320-test"
    _raw(history).symlink_to(inside, target_is_directory=True)
    settings = _settings(_list("a", 2))

    outcome = _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history)

    assert list(outcome.stored) == ["a"]
    assert outcome.raw_pages_not_written == 2
    assert not inside.exists()


@pytest.fixture
def served(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The review page's directory, in the test's own folder, so a link can point into it."""
    directory = tmp_path / "served"
    directory.mkdir()
    monkeypatch.setattr("autoscout.review_page.REVIEW_PAGE_DIR", directory)
    return directory


@pytest.mark.parametrize("linked", ["date", "marketplace"])
def test_a_raw_date_or_marketplace_folder_linked_into_the_review_page_is_not_written(
    linked: str, served: Path, history: AmazonListHistory
) -> None:
    date_folder = _raw(history) / "2026-12-02"
    if linked == "date":
        _raw(history).mkdir()
        date_folder.symlink_to(served, target_is_directory=True)
    else:
        date_folder.mkdir(parents=True)
        (date_folder / "amazon.com").symlink_to(served, target_is_directory=True)
    settings = _settings(_list("a", 2))

    outcome = _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history)

    assert list(outcome.stored) == ["a"]
    assert (outcome.raw_pages_written, outcome.raw_pages_not_written) == (0, 2)
    assert list(served.iterdir()) == []


def test_a_raw_page_name_that_is_a_link_is_not_written_through(tmp_path: Path, history: AmazonListHistory) -> None:
    target = tmp_path / "elsewhere.html"
    target.write_text("kept", encoding="utf-8")
    folder = _raw(history) / "2026-12-02" / "amazon.com"
    folder.mkdir(parents=True)
    (folder / "a-p1-pass1.html").symlink_to(target)
    settings = _settings(_list("a", 2))

    outcome = _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history)

    assert list(outcome.stored) == ["a"]
    assert (outcome.raw_pages_written, outcome.raw_pages_not_written) == (1, 1)
    assert target.read_text(encoding="utf-8") == "kept"
    assert (folder / "a-p2-pass1.html").read_text(encoding="utf-8") == PAGE_2


def test_an_old_raw_date_folder_that_is_a_link_is_removed_and_its_target_kept(
    tmp_path: Path, history: AmazonListHistory
) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "x-p1.html").write_text("x", encoding="utf-8")
    _raw(history).mkdir()
    old = _raw(history) / "2026-11-20"
    old.symlink_to(elsewhere, target_is_directory=True)
    settings = _settings(_list("a", 2))

    _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), history)

    assert not old.is_symlink() and not old.exists()
    assert _files(elsewhere) == ["x-p1.html"]


def test_a_pass_through_a_linked_history_keeps_and_prunes_raw_pages_beside_the_real_file(tmp_path: Path) -> None:
    real, linked = tmp_path / "real", tmp_path / "linked"
    AmazonListHistory(real / "history.sqlite3")
    linked.mkdir()
    (linked / "history.sqlite3").symlink_to(real / "history.sqlite3")
    settings = _settings(_list("a", 2))
    _pass(settings, Site(settings).serve("a", {"body": BOT_CHECK}), AmazonListHistory(real / "history.sqlite3"))
    old = real / "raw" / "2026-11-20" / "amazon.com"
    old.mkdir(parents=True)
    (old / "x-p1.html").write_text("x", encoding="utf-8")

    _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2), AmazonListHistory(linked / "history.sqlite3"))

    assert not (linked / "raw").exists()
    assert _files(real / "raw") == [
        "2026-12-02/amazon.com/a-p1-pass1.html",
        "2026-12-02/amazon.com/a-p1-pass2.html",
        "2026-12-02/amazon.com/a-p2-pass2.html",
    ]


# --- The command: the lock and the scheduled form ------------------------------------------


def _config(tmp_path: Path, *lists: dict[str, Any]) -> Path:
    config = tmp_path / "amazon.json"
    config.write_text(json.dumps(_raw_settings(*lists)), encoding="utf-8")
    return config


def _command(config: Path, site: Site, today: date, **kwargs: Any) -> int:
    return collect_amazon_lists_command(
        config, today=today, now=lambda: CAPTURED, fetch=site, pause=site.pause, monotonic=site.clock, **kwargs
    )


@pytest.fixture
def another_pass() -> Iterator[None]:
    """Another pass holding the lock: a descriptor of its own on the lock file, under ``flock``."""
    lock = history_dir() / "pass.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        yield
    finally:
        os.close(descriptor)


@pytest.mark.usefixtures("another_pass")
def test_a_manual_pass_while_another_runs_makes_no_request_and_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, _list("a", 2))
    site = Site(load_settings(config)).serve("a", PAGE_1, PAGE_2)

    assert _command(config, site, WEDNESDAY) == 2

    assert json.loads(capsys.readouterr().out)["reason_code"] == "amazon_pass_in_progress"
    assert site.calls == []
    assert open_history().last_pass() is None


@pytest.mark.usefixtures("another_pass")
def test_a_scheduled_pass_while_another_runs_makes_no_request_and_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, _list("a", 2))
    site = Site(load_settings(config)).serve("a", PAGE_1, PAGE_2)

    assert _command(config, site, WEDNESDAY, scheduled=True) == 0

    assert capsys.readouterr().out.splitlines() == [amazon_list_pass.SCHEDULED_SKIP_RUNNING]
    assert site.calls == []


@pytest.mark.usefixtures("another_pass")
@pytest.mark.parametrize("scheduled", [False, True], ids=["manual", "scheduled"])
def test_a_pass_while_another_holds_the_lock_and_a_write_on_the_history_does_not_wait_on_the_history(
    scheduled: bool, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, _list("a", 2))
    site = Site(load_settings(config)).serve("a", PAGE_1, PAGE_2)
    writer = sqlite3.connect(open_history().path, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        exit_code = _command(config, site, WEDNESDAY, scheduled=scheduled)
        took = time.monotonic() - started
    finally:
        writer.execute("ROLLBACK")
        writer.close()

    output = capsys.readouterr().out
    if scheduled:
        assert (exit_code, output.splitlines()) == (0, [amazon_list_pass.SCHEDULED_SKIP_RUNNING])
    else:
        assert (exit_code, json.loads(output)["reason_code"]) == (2, "amazon_pass_in_progress")
    assert site.calls == []
    assert took < 2


def test_the_lock_is_let_go_when_the_pass_ends(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _config(tmp_path, _list("a", 2), _list("b", 77))
    settings = load_settings(config)

    assert _command(config, Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", {"body": BOT_CHECK}), WEDNESDAY) == 0
    assert _command(config, Site(settings).serve("b", PAGE_1, PAGE_2), WEDNESDAY) == 0
    capsys.readouterr()
    assert open_history().list_status("amazon.com", "b").last_outcome == "stored"


def test_a_lock_that_is_a_symbolic_link_is_refused_and_what_it_points_to_is_untouched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, _list("a", 2))
    site = Site(load_settings(config)).serve("a", PAGE_1, PAGE_2)
    history = open_history()
    before = history.path.read_bytes()
    lock = history.path.parent / "pass.lock"
    lock.symlink_to(history.path)

    assert _command(config, site, WEDNESDAY) == 2

    assert json.loads(capsys.readouterr().out)["reason_code"] == "amazon_history_unusable"
    assert site.calls == []
    assert history.path.read_bytes() == before
    assert pass_lock_held(lock)


def test_a_pass_through_a_linked_history_and_one_through_its_real_path_take_one_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real, linked = tmp_path / "real", tmp_path / "linked"
    monkeypatch.setenv(HISTORY_DIR_ENV, str(real))
    open_history()
    linked.mkdir()
    (linked / "history.sqlite3").symlink_to(real / "history.sqlite3")
    config = _config(tmp_path, _list("a", 2))
    settings = load_settings(config)
    first, second = Site(settings).serve("a", PAGE_1, PAGE_2), Site(settings).serve("a", PAGE_1, PAGE_2)
    second_exit: list[int] = []

    def fetch(url: str, allowance_seconds: float) -> Mapping[str, Any]:
        if not second_exit:
            # While the first pass holds its lock, a second one starts through the real path.
            monkeypatch.setenv(HISTORY_DIR_ENV, str(real))
            second_exit.append(_command(config, second, WEDNESDAY))
        return first(url, allowance_seconds)

    monkeypatch.setenv(HISTORY_DIR_ENV, str(linked))
    assert (
        collect_amazon_lists_command(
            config, today=WEDNESDAY, now=lambda: CAPTURED, fetch=fetch, pause=first.pause, monotonic=first.clock
        )
        == 0
    )

    assert second_exit == [2] and second.calls == []
    assert '"reason_code": "amazon_pass_in_progress"' in capsys.readouterr().out
    assert len(first.calls) == 2


@pytest.mark.parametrize("today", [SUNDAY, MONDAY], ids=["Sunday", "Monday"])
def test_a_scheduled_pass_on_a_weekday_without_lists_makes_no_request(
    today: date, capsys: pytest.CaptureFixture[str]
) -> None:
    site = Site(load_settings(SHIPPED_CONFIG))

    assert _command(SHIPPED_CONFIG, site, today, scheduled=True) == 0

    assert capsys.readouterr().out.splitlines() == [amazon_list_pass.SCHEDULED_SKIP_NO_LISTS]
    assert site.calls == []
    assert open_history().last_pass() is None


def test_a_scheduled_pass_reads_only_the_lists_of_its_weekday(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, _list("tuesdays", 2, "tuesday"), _list("wednesdays", 77))
    site = Site(load_settings(config)).serve("tuesdays", PAGE_1, PAGE_2).serve("wednesdays", PAGE_1, PAGE_2)

    assert _command(config, site, WEDNESDAY, scheduled=True) == 0

    report = json.loads(capsys.readouterr().out)
    assert (report["status"], report["lists_requested"], report["lists_stored"]) == ("stored", 1, 1)
    assert all("/books/77/" in url for url in site.calls)
    history = open_history()
    assert history.newest_snapshot_date("amazon.com", "tuesdays") is None
    assert history.last_pass() == PassRecord(WEDNESDAY, True, "2026-12-02T22:40:05Z", "2026-12-02T22:40:05Z")


@pytest.mark.parametrize("first_page", [PAGE_1, BOT_CHECK], ids=["after a stored pass", "after a refused pass"])
def test_a_second_scheduled_pass_on_one_date_makes_no_request_and_a_manual_pass_still_runs(
    first_page: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, _list("a", 2), _list("b", 77))
    settings = load_settings(config)
    _command(
        config, Site(settings).serve("a", first_page, PAGE_2).serve("b", first_page, PAGE_2), WEDNESDAY, scheduled=True
    )
    capsys.readouterr()

    again = Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", PAGE_1, PAGE_2)
    assert _command(config, again, WEDNESDAY, scheduled=True) == 0
    assert capsys.readouterr().out.splitlines() == [amazon_list_pass.SCHEDULED_SKIP_ATTEMPTED]
    assert again.calls == []

    manual = Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", PAGE_1, PAGE_2)
    assert _command(config, manual, WEDNESDAY) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == ("nothing_missing" if first_page == PAGE_1 else "stored")


def test_a_scheduled_pass_on_unchecked_code_makes_no_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, _list("a", 2))
    site = Site(load_settings(config)).serve("a", PAGE_1, PAGE_2)

    assert _command(config, site, WEDNESDAY, scheduled=True, code_passed=lambda: False) == 0

    assert capsys.readouterr().out.splitlines() == [AMAZON_SKIPPED_UNCHECKED_LINE]
    assert site.calls == []
    assert open_history().last_pass() is None


def test_a_scheduled_pass_that_stores_nothing_names_its_stage_and_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, _list("a", 2))
    site = Site(load_settings(config)).serve("a", {"body": BOT_CHECK})

    assert _command(config, site, WEDNESDAY, scheduled=True, code_passed=lambda: True) == 2

    output = capsys.readouterr().out
    assert output.splitlines()[-1] == failure_line(amazon_list_pass.STAGE_NAME, "amazon_refused")
    report = json.loads(output[: output.rindex("}") + 1])
    assert report["lists_failed"] == {"amazon_refused": 1}


def test_a_scheduled_pass_that_cannot_start_names_its_stage_and_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "amazon.json"
    config.write_text("{", encoding="utf-8")

    assert collect_amazon_lists_command(config, scheduled=True, today=WEDNESDAY) == 2

    assert capsys.readouterr().out.splitlines()[-1] == failure_line(
        amazon_list_pass.STAGE_NAME, "amazon_config_invalid"
    )


def test_the_command_reports_the_retry_and_the_raw_pages(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _config(tmp_path, _list("a", 2))
    site = Site(load_settings(config)).serve("a", [{"status": None, "body": ""}, PAGE_1], PAGE_2)

    assert _command(config, site, WEDNESDAY) == 0

    report = json.loads(capsys.readouterr().out)
    assert (report["retry_used"], report["raw_pages_written"], report["raw_pages_not_written"]) == (1, 2, 0)
    assert report["pass_record_complete"] is True


# --- The configuration ---------------------------------------------------------------------


def test_the_shipped_configuration_allows_a_pass_fifteen_minutes() -> None:
    assert load_settings(SHIPPED_CONFIG).pass_allowance_seconds == 900


def test_the_shipped_configuration_allows_a_pass_four_requests() -> None:
    # The operator's decision of 2026-12-05: Amazon refused the fifth request in a row from the home address.
    assert load_settings(SHIPPED_CONFIG).max_requests_per_pass == 4


@pytest.mark.parametrize("cap", [0, -1, 2.5, 4.0, "4", True, float("nan"), None])
def test_a_request_cap_that_is_no_positive_integer_is_refused(cap: Any) -> None:
    with pytest.raises(AmazonListsConfigError) as refused:
        settings_from_mapping(_raw_settings(_list("a", 2), max_requests=cap))
    assert refused.value.reason_code == "amazon_config_invalid"


def test_a_configuration_without_a_request_cap_is_refused() -> None:
    raw = _raw_settings(_list("a", 2))
    del raw["max_requests_per_pass"]
    with pytest.raises(AmazonListsConfigError) as refused:
        settings_from_mapping(raw)
    assert refused.value.reason_code == "amazon_config_invalid"


@pytest.mark.parametrize("allowance", [0, -5, 0.5, float("inf"), float("nan"), "900", None])
def test_an_allowance_that_is_no_finite_positive_number_is_refused(allowance: Any) -> None:
    with pytest.raises(AmazonListsConfigError) as refused:
        settings_from_mapping(_raw_settings(_list("a", 2), allowance=allowance))
    assert refused.value.reason_code == "amazon_config_invalid"

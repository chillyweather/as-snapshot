"""The Amazon Best Sellers list pass and the Amazon list history (#1319).

Every test enters at the page-fetch function or the command, with trimmed
copies of real list pages and the real bot-check page, and asserts on the
pass outcome, the history's answers or the command's output.
"""

from __future__ import annotations

import gzip
import html
import http.client
import io
import json
import re
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC
from datetime import date
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler
from urllib.request import OpenerDirector
from urllib.request import ProxyHandler

import pytest

from autoscout.amazon_list_history import HISTORY_DIR_ENV
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import HistoryError
from autoscout.amazon_list_history import Snapshot
from autoscout.amazon_list_history import StoredPosition
from autoscout.amazon_list_history import open_history
from autoscout.amazon_list_pass import AmazonListsConfigError
from autoscout.amazon_list_pass import Fetch
from autoscout.amazon_list_pass import PassSettings
from autoscout.amazon_list_pass import collect_amazon_lists_command
from autoscout.amazon_list_pass import load_settings
from autoscout.amazon_list_pass import page_fetcher
from autoscout.amazon_list_pass import run_pass
from autoscout.amazon_list_pass import settings_from_mapping
from autoscout.repository_root import repository_root
from tests.amazon_door import admitted
from tests.amazon_door import door_fetcher
from tests.pacing_clock import moving_pause

FIXTURES = Path(__file__).parent / "fixtures" / "issue-1319-amazon-best-sellers"
PAGE_1 = (FIXTURES / "biographies-page-1.html").read_text(encoding="utf-8")
PAGE_2 = (FIXTURES / "biographies-page-2.html").read_text(encoding="utf-8")
BOT_CHECK = (FIXTURES / "refusal-bot-check.html").read_text(encoding="utf-8")
SHIPPED_CONFIG = repository_root() / "configs" / "amazon-best-sellers.json"

WEDNESDAY = date(2026, 12, 2)
CAPTURED = datetime(2026, 12, 2, 22, 40, 5, tzinfo=UTC)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
TEMPLATE = (
    "https://www.{host}/best-sellers-books-Amazon/zgbs/books/{{category}}/ref=zg_bs_pg_{{page}}_books?pg={{page}}"
)


# --- Building configurations, sites and pages ----------------------------------------------


def _list(list_id: str, category: int, weekday: str = "wednesday", marketplace: str = "amazon.com") -> dict[str, Any]:
    return {
        "list_id": list_id,
        "marketplace": marketplace,
        "category_number": category,
        "display_name": "Biographies & Memoirs",
        "heading": "Biographies",
        "weekday": weekday,
    }


def _raw_settings(*lists: dict[str, Any], lists_per_pass: int = 2) -> dict[str, Any]:
    return {
        "pause_seconds": 90,
        "request_timeout_seconds": 30,
        "pass_allowance_seconds": 900,
        "lists_per_pass": lists_per_pass,
        "max_requests_per_pass": 4,
        "user_agent": UA,
        "marketplaces": {
            host: {"page_url_template": TEMPLATE.format(host=host), "accept_language": "en-US,en;q=0.9"}
            for host in ("amazon.com", "amazon.de")
        },
        "lists": list(lists),
    }


def _settings(*lists: dict[str, Any], lists_per_pass: int = 2) -> PassSettings:
    return settings_from_mapping(_raw_settings(*lists, lists_per_pass=lists_per_pass))


class Site:
    """The page-fetch function: serves the pages it was given and records every request."""

    def __init__(self, settings: PassSettings) -> None:
        self.settings = settings
        self.responses: dict[str, Mapping[str, Any]] = {}
        self.calls: list[str] = []

    def serve(self, list_id: str, *pages: str | Mapping[str, Any]) -> Site:
        listing = next(listing for listing in self.settings.lists if listing.list_id == list_id)
        for number, page in enumerate(pages, start=1):
            url = self.settings.page_url(listing, number)
            response = {"body": page} if isinstance(page, str) else dict(page)
            self.responses[url] = {"status": 200, "truncated": False, "resolved_url": url, **response}
        return self

    def __call__(self, url: str, allowance_seconds: float | None = None) -> Mapping[str, Any]:
        self.calls.append(url)
        assert url in self.responses, f"unexpected request {url}"
        return self.responses[url]


def _pass(
    settings: PassSettings, site: Site, history: AmazonListHistory, today: date = WEDNESDAY, **kwargs: Any
) -> Any:
    return run_pass(settings, history, today=today, now=lambda: CAPTURED, fetch=site, pause=lambda _: None, **kwargs)


@pytest.fixture
def history(tmp_path: Path) -> AmazonListHistory:
    return AmazonListHistory(tmp_path / "history" / "history.sqlite3")


_RECS = re.compile(r'data-client-recs-list="([^"]*)"')
_CARD = '<li class="zg-no-numbers">'


def _entries(body: str) -> list[dict[str, Any]]:
    match = _RECS.search(body)
    assert match is not None
    entries: list[dict[str, Any]] = json.loads(html.unescape(match.group(1)))
    return entries


def _with_entries(body: str, entries: list[dict[str, Any]]) -> str:
    attribute = html.escape(json.dumps(entries, separators=(",", ":")), quote=True)
    return _RECS.sub(lambda _: f'data-client-recs-list="{attribute}"', body, count=1)


def _without_cards_from(body: str, index: int) -> str:
    """*body* without its cards from the *index*-th (0-based) on."""
    starts = [match.start() for match in re.finditer(re.escape(_CARD), body)]
    end = body.index("</li>", starts[-1]) + len("</li>")
    return body[: starts[index]] + body[end:]


def _card_markup(body: str, rank: int) -> str:
    start = body.index(f'<span class="zg-bdg-text">#{rank}</span>')
    start = body.rindex(_CARD, 0, start)
    return body[start : body.index("</li>", start) + len("</li>")]


def _replace_in_card(body: str, rank: int, old: str, new: str) -> str:
    card = _card_markup(body, rank)
    assert old in card
    return body.replace(card, card.replace(old, new, 1), 1)


def _without_next_page(body: str) -> str:
    """*body* with a pagination that ends on its own page, linking to no page 2."""
    nav = re.search(r'<nav aria-label="pagination".*?</nav>', body, re.DOTALL)
    assert nav is not None
    page_1_only = re.sub(r'<li aria-label="Page 2".*?</li>|<li class="a-last">.*?</li>', "", nav.group(0))
    assert "pg=2" not in page_1_only
    return body.replace(nav.group(0), page_1_only, 1)


def _answer(snapshot: Snapshot | None) -> str:
    return json.dumps(asdict(snapshot) if snapshot else None, default=str, ensure_ascii=False, sort_keys=True)


# --- Recorded pages ------------------------------------------------------------------------


def test_recorded_pages_store_one_hundred_positions_with_the_cards_the_pages_send(history: AmazonListHistory) -> None:
    settings = _settings(_list("biographies-memoirs", 2))
    outcome = _pass(settings, Site(settings).serve("biographies-memoirs", PAGE_1, PAGE_2), history)

    assert list(outcome.stored) == ["biographies-memoirs"]
    snapshot = history.snapshot("amazon.com", "biographies-memoirs", WEDNESDAY)
    assert snapshot is not None
    assert (snapshot.marketplace, snapshot.category_number, snapshot.display_name) == (
        "amazon.com",
        2,
        "Biographies & Memoirs",
    )
    assert snapshot.captured_at_utc == "2026-12-02T22:40:05Z"
    assert [position.rank for position in snapshot.positions] == list(range(1, 101))
    assert [position.rank for position in snapshot.positions if position.has_card] == [
        *range(1, 31),
        *range(51, 81),
    ]
    by_rank = {position.rank: position for position in snapshot.positions}
    assert by_rank[1] == StoredPosition(
        rank=1,
        identifier="B0H5L916Q4",
        kind="other",
        isbn13=None,
        has_card=True,
        title="In the Shadow of Eight: Surviving the Reality of My Childhood",
        author="Collin Gosselin",
        rating="4.8",
        ratings_count=10027,
    )
    assert by_rank[3] == StoredPosition(
        rank=3,
        identifier="0553384619",
        kind="print",
        isbn13="9780553384611",
        has_card=True,
        title="The Snowball: Warren Buffett and the Business of Life",
        author="Alice Schroeder",
        rating="4.6",
        ratings_count=5075,
    )
    # An ISBN-10 whose check digit is X.
    assert (by_rank[30].identifier, by_rank[30].kind, by_rank[30].isbn13) == ("164845089X", "print", "9781648450891")
    assert (by_rank[30].rating, by_rank[30].ratings_count) == ("4.7", 6259)
    assert (by_rank[58].title, by_rank[58].author, by_rank[58].ratings_count) == (
        "Educated: A Memoir",
        "Tara Westover",
        233598,
    )
    # Card 80 of the recorded page 2 shows no rating.
    assert (by_rank[80].title, by_rank[80].has_card, by_rank[80].rating, by_rank[80].ratings_count) == (
        "Do You.: How to Bet on Yourself by Being Yourself",
        True,
        None,
        None,
    )
    # A position without a card carries only its identifier and rank.
    assert by_rank[31].has_card is False
    assert (by_rank[31].title, by_rank[31].author, by_rank[31].rating, by_rank[31].ratings_count) == (None,) * 4
    assert by_rank[100].identifier == "0593854284"
    assert outcome.counts() == {
        "lists_requested": 1,
        "lists_stored": 1,
        "lists_failed": {},
        "lists_not_due": 0,
        "lists_left_for_next_pass": 0,
        "positions_stored": 100,
        "cards_stored": 60,
        "print_positions": sum(position.kind == "print" for position in snapshot.positions),
        "retry_used": 0,
        "raw_pages_written": 2,
        "raw_pages_not_written": 0,
        "pass_record_complete": True,
    }


def test_a_card_without_ratings_stores_absent_values_and_an_isbn10_gives_its_isbn13(
    history: AmazonListHistory,
) -> None:
    rating_block = re.search(r'<div class="a-row"><div class="a-icon-row">.*?</a></div></div>', _card_markup(PAGE_1, 2))
    assert rating_block is not None
    # An ISBN-10 that names no other position of either page, whose check digit is X.
    page = _replace_in_card(PAGE_1, 2, rating_block.group(0), "").replace("B0H5L916Q4", "081298806X")
    settings = _settings(_list("biographies-memoirs", 2))
    _pass(settings, Site(settings).serve("biographies-memoirs", page, PAGE_2), history)

    snapshot = history.snapshot("amazon.com", "biographies-memoirs", WEDNESDAY)
    assert snapshot is not None
    first, second = snapshot.positions[:2]
    assert (first.identifier, first.kind, first.isbn13) == ("081298806X", "print", "9780812988062")
    assert (second.title, second.author, second.has_card) == ("The Steps: A Memoir", "Sylvester Stallone", True)
    assert (second.rating, second.ratings_count) == (None, None)


# --- Fail closed ---------------------------------------------------------------------------


def _rank_gap(body: str) -> str:
    entries = _entries(body)
    del entries[39]
    return _with_entries(body, entries)


def _cut_list(body: str) -> str:
    match = _RECS.search(body)
    assert match is not None
    return body.replace(match.group(1), match.group(1)[:-300], 1)


def _cut_inside_card(body: str, rank: int, before: str) -> str:
    """*body* cut inside the card at *rank*, just before *before*: the cards up to it look whole."""
    card_start = body.index(_card_markup(body, rank))
    return body[: body.index(before, card_start)]


def _identifier(body: str, index: int) -> str:
    identifier: str = _entries(body)[index]["id"]
    return identifier


BAD_PAGES: dict[str, tuple[int, str | Mapping[str, Any], str]] = {
    "wrong heading": (
        1,
        PAGE_1.replace("Best Sellers in Biographies", "Best Sellers in History"),
        "amazon_wrong_heading",
    ),
    "embedded list missing": (1, _RECS.sub("data-other-list=", PAGE_1, count=1), "amazon_malformed"),
    "embedded list cut": (2, _cut_list(PAGE_2), "amazon_malformed"),
    "page cut among the cards": (2, PAGE_2[: PAGE_2.index(_card_markup(PAGE_2, 70))], "amazon_card_count"),
    "card identifier differs": (
        1,
        _replace_in_card(PAGE_1, 5, 'data-asin="B00X0TKUS0"', 'data-asin="B00X0TKUS1"'),
        "amazon_card_mismatch",
    ),
    "rank gap": (1, _rank_gap(PAGE_1), "amazon_rank_gap"),
    "wrong card count": (2, _without_cards_from(PAGE_2, 29), "amazon_card_count"),
    "card without a title": (
        1,
        _replace_in_card(PAGE_1, 17, ">Greenlights</div>", "></div>"),
        "amazon_card_incomplete",
    ),
    "rating in another form": (
        1,
        _replace_in_card(PAGE_1, 4, "4.7 out of 5 stars</span>", "4,7 von 5 Sternen</span>"),
        "amazon_malformed",
    ),
    "transport cut the body": (1, {"body": PAGE_1, "truncated": True}, "amazon_truncated"),
    # On page 1: the 503 and its retry are two requests, so the other list's two pages still fit the 4 a pass.
    "not HTTP 200": (1, {"status": 503, "body": ""}, "amazon_http"),
    "redirect": (1, {"status": 301, "body": ""}, "amazon_http"),
    "followed elsewhere": (1, {"resolved_url": "https://www.amazon.com/somewhere-else"}, "amazon_http"),
    "page ends where the grid would close": (1, PAGE_1[: PAGE_1.index("</ol>")], "amazon_truncated"),
    # Card 30 keeps its identifier, rank, title and author; only its rating and the rest of the page are gone.
    "page cut inside the 30th card": (
        1,
        _cut_inside_card(PAGE_1, 30, '<div class="a-row"><div class="a-icon-row">'),
        "amazon_truncated",
    ),
    "short page 1 that links to page 2": (1, _with_entries(PAGE_1, _entries(PAGE_1)[:40]), "amazon_rank_gap"),
    "an identifier on both pages": (
        2,
        PAGE_2.replace(_identifier(PAGE_2, 0), _identifier(PAGE_1, 0)),
        "amazon_list_shifted",
    ),
}


@pytest.mark.parametrize("case", BAD_PAGES, ids=list(BAD_PAGES))
def test_a_bad_page_fails_its_list_alone_and_stores_nothing_of_it(case: str, history: AmazonListHistory) -> None:
    page_number, bad, reason_code = BAD_PAGES[case]
    settings = _settings(_list("broken", 2), _list("healthy", 77))
    pages: list[str | Mapping[str, Any]] = [PAGE_1, PAGE_2]
    pages[page_number - 1] = bad
    site = Site(settings).serve("broken", *pages).serve("healthy", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert dict(outcome.failed) == {"broken": reason_code}
    assert list(outcome.stored) == ["healthy"]
    assert history.snapshot("amazon.com", "broken", WEDNESDAY) is None
    assert history.newest_snapshot_date("amazon.com", "broken") is None
    healthy = history.snapshot("amazon.com", "healthy", WEDNESDAY)
    assert healthy is not None and len(healthy.positions) == 100


@pytest.mark.parametrize("status", [200, 503])
def test_the_recorded_bot_check_ends_the_pass_with_no_further_request(status: int, history: AmazonListHistory) -> None:
    settings = _settings(_list("first", 2), _list("second", 77), _list("third", 78), lists_per_pass=3)
    site = (
        Site(settings)
        .serve("first", PAGE_1, {"status": status, "body": BOT_CHECK})
        .serve("second", PAGE_1, PAGE_2)
        .serve("third", PAGE_1, PAGE_2)
    )

    outcome = _pass(settings, site, history)

    assert site.calls == [settings.page_url(settings.lists[0], 1), settings.page_url(settings.lists[0], 2)]
    assert dict(outcome.failed) == {"first": "amazon_refused", "second": "amazon_refused", "third": "amazon_refused"}
    assert not outcome.stored
    assert all(history.newest_snapshot_date("amazon.com", list_id) is None for list_id in ("first", "second", "third"))


def test_a_cut_bot_check_ends_the_pass_as_a_refusal(history: AmazonListHistory) -> None:
    settings = _settings(_list("first", 2), _list("second", 77))
    cut = {"body": BOT_CHECK[: BOT_CHECK.lower().index("validatecaptcha") + 100], "truncated": True}
    site = Site(settings).serve("first", cut).serve("second", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert dict(outcome.failed) == {"first": "amazon_refused", "second": "amazon_refused"}
    assert site.calls == [settings.page_url(settings.lists[0], 1)]


@pytest.mark.parametrize(
    "answer",
    [{"status": 200, "truncated": True}, {"status": 503, "truncated": False}, {"status": 200, "resolved_url": "x"}],
    ids=["cut at 200", "a 503", "another address"],
)
def test_the_opening_bytes_of_a_bot_check_without_its_markers_end_the_pass_as_a_refusal(
    answer: dict[str, Any], history: AmazonListHistory
) -> None:
    opening = BOT_CHECK.encode("utf-8")[:774].decode("utf-8")
    assert "validatecaptcha" not in opening.lower() and "automated access" not in opening.lower()
    settings = _settings(_list("first", 2), _list("second", 77))
    site = Site(settings).serve("first", {"body": opening, **answer}).serve("second", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert dict(outcome.failed) == {"first": "amazon_refused", "second": "amazon_refused"}
    assert site.calls == [settings.page_url(settings.lists[0], 1)]


@pytest.mark.parametrize(
    ("answer", "reason_code"),
    [({"status": None}, "amazon_http"), ({"status": 200, "truncated": True}, "amazon_truncated")],
    ids=["no answer", "cut to nothing"],
)
def test_an_empty_body_is_no_refusal_and_the_pass_goes_on(
    answer: dict[str, Any], reason_code: str, history: AmazonListHistory
) -> None:
    settings = _settings(_list("first", 2), _list("second", 77))
    site = Site(settings).serve("first", {"body": "", **answer}).serve("second", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert dict(outcome.failed) == {"first": reason_code}
    assert list(outcome.stored) == ["second"]


def test_a_complete_empty_answer_fails_its_list_alone_and_the_pass_goes_on(history: AmazonListHistory) -> None:
    settings = _settings(_list("first", 2), _list("second", 77))
    site = (
        Site(settings).serve("first", {"body": "", "status": 200, "truncated": False}).serve("second", PAGE_1, PAGE_2)
    )

    outcome = _pass(settings, site, history)

    assert dict(outcome.failed) == {"first": "amazon_malformed"}
    assert list(outcome.stored) == ["second"]


def test_a_book_about_automated_access_is_no_refusal(history: AmazonListHistory) -> None:
    title = "The Snowball: Warren Buffett and the Business of Life"
    card = _card_markup(PAGE_1, 3)
    assert card.count(title) == 2
    page = PAGE_1.replace(card, card.replace(title, "Automated Access Control"), 1)
    settings = _settings(_list("a", 2))

    outcome = _pass(settings, Site(settings).serve("a", page, PAGE_2), history)

    assert list(outcome.stored) == ["a"]
    snapshot = history.snapshot("amazon.com", "a", WEDNESDAY)
    assert snapshot is not None and snapshot.positions[2].title == "Automated Access Control"


def test_a_list_on_a_marketplace_without_page_rules_fails_with_no_request(history: AmazonListHistory) -> None:
    settings = _settings(_list("german", 2, marketplace="amazon.de"), _list("american", 2))
    site = Site(settings).serve("american", PAGE_1, PAGE_2)

    outcome = _pass(settings, site, history)

    assert dict(outcome.failed) == {"german": "amazon_marketplace_unsupported"}
    assert list(outcome.stored) == ["american"]
    assert all("amazon.de" not in url for url in site.calls)


def test_a_shorter_category_is_stored_from_the_positions_it_has(history: AmazonListHistory) -> None:
    short_first = _without_next_page(_with_entries(PAGE_1, _entries(PAGE_1)[:40]))
    short_second = _without_cards_from(_with_entries(PAGE_2, _entries(PAGE_2)[:20]), 20)
    settings = _settings(_list("one-page", 2), _list("two-pages", 77))
    site = Site(settings).serve("one-page", short_first).serve("two-pages", PAGE_1, short_second)

    outcome = _pass(settings, site, history)

    assert list(outcome.stored) == ["one-page", "two-pages"]
    # A category that ends on page 1 has no page 2 to request.
    assert settings.page_url(settings.lists[0], 2) not in site.calls
    one_page = history.snapshot("amazon.com", "one-page", WEDNESDAY)
    two_pages = history.snapshot("amazon.com", "two-pages", WEDNESDAY)
    assert one_page is not None and two_pages is not None
    assert [position.rank for position in one_page.positions] == list(range(1, 41))
    assert [position.rank for position in two_pages.positions] == list(range(1, 71))
    assert [position.rank for position in two_pages.positions if position.has_card] == [*range(1, 31), *range(51, 71)]


def test_a_short_page_linking_to_page_2_on_the_alternate_route_fails_as_a_rank_gap(
    history: AmazonListHistory,
) -> None:
    short = _without_next_page(_with_entries(PAGE_1, _entries(PAGE_1)[:40]))
    short = short.replace("</body>", '<a href="/gp/bestsellers/books/2?ie=UTF8&amp;pg=2">2</a></body>', 1)
    settings = _settings(_list("one-page", 2))

    outcome = _pass(settings, Site(settings).serve("one-page", short), history)

    assert dict(outcome.failed) == {"one-page": "amazon_rank_gap"}
    assert history.newest_snapshot_date("amazon.com", "one-page") is None


# --- Which lists a pass reads --------------------------------------------------------------


def test_a_malformed_link_on_a_short_page_is_no_link_to_a_next_page(history: AmazonListHistory) -> None:
    short = _without_next_page(_with_entries(PAGE_1, _entries(PAGE_1)[:40]))
    links = '<a href="http://[::1">a</a><a href="http://[::1/zgbs/books/2/?pg=2">b</a>'
    short = short.replace("</body>", links + "</body>", 1)
    assert links in short
    settings = _settings(_list("one-page", 2))
    site = Site(settings).serve("one-page", short)

    outcome = _pass(settings, site, history)

    assert list(outcome.stored) == ["one-page"]
    assert site.calls == [settings.page_url(settings.lists[0], 1)]


def test_a_list_with_a_snapshot_since_its_due_date_is_not_requested_and_snapshots_are_never_rewritten(
    history: AmazonListHistory,
) -> None:
    settings = _settings(_list("biographies-memoirs", 2))
    site = Site(settings).serve("biographies-memoirs", PAGE_1, PAGE_2)
    _pass(settings, site, history)
    first = _answer(history.snapshot("amazon.com", "biographies-memoirs", WEDNESDAY))

    for later_day in (WEDNESDAY, date(2026, 12, 3), date(2026, 12, 8)):
        again = _pass(settings, site, history, today=later_day)
        assert again.nothing_missing and again.not_due == ("biographies-memoirs",)
    assert len(site.calls) == 2

    next_wednesday = date(2026, 12, 9)
    renamed = PAGE_1.replace("In the Shadow of Eight", "Another Title")
    outcome = _pass(
        settings, Site(settings).serve("biographies-memoirs", renamed, PAGE_2), history, today=next_wednesday
    )

    assert list(outcome.stored) == ["biographies-memoirs"]
    assert _answer(history.snapshot("amazon.com", "biographies-memoirs", WEDNESDAY)) == first
    newer = history.snapshot("amazon.com", "biographies-memoirs", next_wednesday)
    assert newer is not None and str(newer.positions[0].title).startswith("Another Title")
    assert history.newest_snapshot_date("amazon.com", "biographies-memoirs") == next_wednesday


def test_missing_lists_are_read_oldest_due_date_first_up_to_the_cap(history: AmazonListHistory) -> None:
    friday = date(2026, 12, 4)
    settings = _settings(
        _list("friday", 4736, "friday"),
        _list("wednesday", 3, "wednesday"),
        _list("saturday", 22, "saturday"),
        _list("tuesday", 9, "tuesday"),
        _list("saturday-too", 5, "saturday"),
    )
    site = Site(settings)
    for listing in settings.lists:
        site.serve(listing.list_id, PAGE_1, PAGE_2)

    first = _pass(settings, site, history, today=friday)
    # Due 2026-11-28 twice (configuration order), then 2026-12-01, 2026-12-02 and 2026-12-04.
    assert first.requested == ("saturday", "saturday-too")
    assert first.left_for_next_pass == ("tuesday", "wednesday", "friday")
    second = _pass(settings, site, history, today=friday)
    assert second.requested == ("tuesday", "wednesday")
    assert set(second.not_due) == {"saturday", "saturday-too"}
    third = _pass(settings, site, history, today=friday)
    assert third.requested == ("friday",)

    # On the next Tuesday the Saturday lists are due again (2026-12-05) and so is the Tuesday list (2026-12-08);
    # the Wednesday and Friday lists have snapshots on or after their due dates.
    tuesday = _pass(settings, site, history, today=date(2026, 12, 8))
    assert (tuesday.requested, tuesday.left_for_next_pass) == (("saturday", "saturday-too"), ("tuesday",))
    assert set(tuesday.not_due) == {"friday", "wednesday"}


def test_named_lists_are_read_only_when_missing_and_still_capped(history: AmazonListHistory) -> None:
    settings = _settings(_list("a", 2), _list("b", 77), _list("c", 78), lists_per_pass=1)
    site = Site(settings)
    for listing in settings.lists:
        site.serve(listing.list_id, PAGE_1, PAGE_2)

    named = _pass(settings, site, history, list_ids=("c", "b"))
    assert (named.requested, named.left_for_next_pass) == (("b",), ("c",))
    again = _pass(settings, site, history, list_ids=("b",))
    assert again.nothing_missing and again.not_due == ("b",)
    with pytest.raises(AmazonListsConfigError) as refused:
        _pass(settings, site, history, list_ids=("nope",))
    assert refused.value.reason_code == "amazon_unknown_list"


# --- The request policy --------------------------------------------------------------------


@pytest.mark.usefixtures("pacing_clock")
def test_requests_are_one_at_a_time_with_the_configured_pause_between_them(history: AmazonListHistory) -> None:
    settings = _settings(_list("a", 2), _list("b", 77))
    site = Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", PAGE_1, PAGE_2)
    events: list[Any] = []

    def fetch(url: str, allowance_seconds: float) -> Mapping[str, Any]:
        events.append("request")
        return site(url)

    def pause(seconds: float) -> None:
        events.append(seconds)
        moving_pause(seconds)

    run_pass(settings, history, today=WEDNESDAY, now=lambda: CAPTURED, fetch=fetch, pause=pause)

    assert events == ["request", 90, "request", 90, "request", 90, "request"]


class _Response(io.BytesIO):
    """A gzipped response of *body*, or of exactly the bytes *wire* when given."""

    def __init__(self, body: bytes, url: str, status: int = 200, *, wire: bytes | None = None) -> None:
        super().__init__(gzip.compress(body) if wire is None else wire)
        self.status = status
        self.headers = {"Content-Encoding": "gzip", "Content-Type": "text/html; charset=UTF-8"}
        self._url = url

    def geturl(self) -> str:
        return self._url


def test_the_page_fetch_presents_a_browser_without_cookies_and_follows_no_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(_list("a", 2))
    url = settings.page_url(settings.lists[0], 1)
    sent: list[Any] = []
    wire = gzip.compress(PAGE_1.encode("utf-8"))

    def opener(request: Any, *, timeout: float) -> _Response:
        sent.append((request, timeout))
        return _Response(b"", request.full_url, wire=wire)

    answer = door_fetcher(monkeypatch, settings, opener)(url)

    request, timeout = sent[0]
    assert request.full_url == url and request.get_method() == "GET" and timeout == 30
    assert dict(request.header_items()) == {
        "User-agent": UA,
        "Accept-language": "en-US,en;q=0.9",
        "Accept": "text/html",
        "Accept-encoding": "gzip",
    }
    assert answer == {
        "status": 200,
        "resolved_url": url,
        "body": PAGE_1,
        "truncated": False,
        "recovered_text": "",
        "received_bytes": wire,
        "abandoned": False,
    }

    def redirecting(request: Any, *, timeout: float) -> Any:
        raise HTTPError(request.full_url, 302, "Found", Message(), io.BytesIO(b""))

    assert door_fetcher(monkeypatch, settings, redirecting)(url)["status"] == 302
    sent.clear()
    assert door_fetcher(monkeypatch, settings, opener)("https://www.example.com/list")["status"] is None
    assert sent == []


class _Uncompressed(io.BytesIO):
    """An uncompressed response that declares *declared* bytes, whatever it sends."""

    def __init__(self, body: bytes, url: str, declared: int) -> None:
        super().__init__(body)
        self.status = 200
        self.headers = {"Content-Type": "text/html; charset=UTF-8", "Content-Length": str(declared)}
        self._url = url

    def geturl(self) -> str:
        return self._url


def test_a_body_shorter_than_its_declared_length_is_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(_list("a", 2))
    url = settings.page_url(settings.lists[0], 1)
    whole = PAGE_1.encode("utf-8")
    # The cut falls after the card grid closes, so the page itself would still pass every check.
    cut = whole[: whole.rindex(b"</ol>") + len(b"</ol>")]

    def answering(body: bytes, declared: int) -> Fetch:
        return door_fetcher(monkeypatch, settings, lambda request, *, timeout: _Uncompressed(body, url, declared))

    assert answering(cut, len(whole))(url)["truncated"] is True
    assert answering(whole, len(whole))(url) == {
        "status": 200,
        "resolved_url": url,
        "body": PAGE_1,
        "truncated": False,
        "recovered_text": "",
        "received_bytes": whole,
        "abandoned": False,
    }


@pytest.mark.parametrize(
    "address",
    [
        "https://www.amazon.com/dp/0451524934",
        "https://www.amazon.com/best-sellers-books-Amazon/zgbs/books/99/?pg=1",
        "https://www.amazon.com/best-sellers-books-Amazon/zgbs/books/2/?pg=3",
        "https://www.amazon.com/dp/0451524934/zgbs/books/2/?pg=1",
        "https://www.amazon.com/best-sellers-books-Amazon/zgbs/books/2/?pg=1&pg=2",
    ],
    ids=["product page", "unconfigured category", "page 3", "list route inside another", "two pages"],
)
def test_the_page_fetch_never_requests_an_address_that_is_no_configured_list_page(
    address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(_list("a", 2))
    sent: list[Any] = []

    def opener(request: Any, *, timeout: float) -> _Response:
        sent.append(request)
        return _Response(PAGE_1.encode("utf-8"), request.full_url)

    assert door_fetcher(monkeypatch, settings, opener)(address)["status"] is None
    assert sent == []


def test_the_page_fetch_uses_no_proxy_from_the_environment_and_follows_no_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("https_proxy", "http://proxy.invalid:3128")
    settings = _settings(_list("a", 2))
    openers: list[OpenerDirector] = []

    def offline(opener: OpenerDirector, request: Any, *args: Any, **kwargs: Any) -> Any:
        openers.append(opener)
        raise URLError("offline")

    monkeypatch.setattr(OpenerDirector, "open", offline)

    assert admitted(page_fetcher(settings))(settings.page_url(settings.lists[0], 1))["status"] is None

    [opener] = openers
    # A ProxyHandler with no proxies opens nothing and so is not among the opener's handlers.
    assert not [handler for handler in opener.handlers if isinstance(handler, ProxyHandler) and handler.proxies]
    redirects = [handler for handler in opener.handlers if isinstance(handler, HTTPRedirectHandler)]
    assert redirects and all(type(handler) is not HTTPRedirectHandler for handler in redirects)


class _BrokenOff(_Response):
    """A response whose body the connection breaks off."""

    def read1(self, size: int = -1) -> bytes:
        raise http.client.IncompleteRead(b"<html>")

    def read(self, size: int | None = -1) -> bytes:
        raise http.client.IncompleteRead(b"<html>")


@pytest.mark.parametrize("break_off", ["body broken off", "bad status line"])
def test_a_broken_off_answer_fails_its_list_alone(
    break_off: str, history: AmazonListHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(_list("broken", 2), _list("healthy", 77))
    broken = settings.page_url(settings.lists[0], 1)
    pages = {
        settings.page_url(settings.lists[1], 1): PAGE_1,
        settings.page_url(settings.lists[1], 2): PAGE_2,
    }

    def opener(request: Any, *, timeout: float) -> _Response:
        if request.full_url == broken:
            if break_off == "bad status line":
                raise http.client.BadStatusLine("")
            return _BrokenOff(b"", request.full_url)
        return _Response(pages[request.full_url].encode("utf-8"), request.full_url)

    outcome = run_pass(
        settings,
        history,
        today=WEDNESDAY,
        now=lambda: CAPTURED,
        fetch=door_fetcher(monkeypatch, settings, opener),
        pause=lambda _: None,
    )

    assert dict(outcome.failed) == {"broken": "amazon_http"}
    assert list(outcome.stored) == ["healthy"]


def test_a_bot_check_whose_compressed_body_ends_early_ends_the_pass_as_a_refusal(
    history: AmazonListHistory, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(_list("first", 2), _list("second", 77))
    refused = settings.page_url(settings.lists[0], 1)
    pages = {settings.page_url(settings.lists[1], 1): PAGE_1, settings.page_url(settings.lists[1], 2): PAGE_2}
    requested: list[str] = []

    def opener(request: Any, *, timeout: float) -> _Response:
        requested.append(request.full_url)
        if request.full_url == refused:
            # The bot check gzipped, without the eight-byte trailer.
            return _Response(b"", request.full_url, wire=gzip.compress(BOT_CHECK.encode("utf-8"))[:-8])
        return _Response(pages[request.full_url].encode("utf-8"), request.full_url)

    outcome = run_pass(
        settings,
        history,
        today=WEDNESDAY,
        now=lambda: CAPTURED,
        fetch=door_fetcher(monkeypatch, settings, opener),
        pause=lambda _: None,
    )

    assert dict(outcome.failed) == {"first": "amazon_refused", "second": "amazon_refused"}
    assert requested == [refused]
    assert not outcome.stored


# --- The history ---------------------------------------------------------------------------


def _position(rank: int) -> StoredPosition:
    return StoredPosition(rank, f"B0000000{rank:02d}", "other", None, False, None, None, None, None)


def test_the_history_answers_one_date_and_never_another_dates_snapshot(history: AmazonListHistory) -> None:
    for marketplace in ("amazon.com", "amazon.de"):
        history.append_snapshot(
            Snapshot(
                marketplace, "bio", WEDNESDAY, 2, "Biographies", "2026-12-02T22:40:05Z", (_position(2), _position(1))
            )
        )

    answer = history.snapshot("amazon.de", "bio", WEDNESDAY)
    assert answer is not None and answer.marketplace == "amazon.de"
    assert [position.rank for position in answer.positions] == [1, 2]
    assert history.snapshot("amazon.com", "bio", date(2026, 12, 3)) is None
    assert history.snapshot("amazon.com", "bio", date(2026, 12, 1)) is None
    assert history.has_snapshot_since("amazon.com", "bio", WEDNESDAY)
    assert not history.has_snapshot_since("amazon.com", "bio", date(2026, 12, 3))
    assert history.newest_snapshot_date("amazon.fr", "bio") is None

    before = _answer(history.snapshot("amazon.com", "bio", WEDNESDAY))
    with pytest.raises(HistoryError) as refused:
        history.append_snapshot(Snapshot("amazon.com", "bio", WEDNESDAY, 2, "Other", "2026-12-03T00:00:00Z", ()))
    assert refused.value.reason_code == "amazon_snapshot_exists"
    assert _answer(history.snapshot("amazon.com", "bio", WEDNESDAY)) == before


def test_a_history_directory_inside_the_checkout_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    inside = repository_root() / "data" / "amazon-lists-issue-1319-test"
    monkeypatch.setenv(HISTORY_DIR_ENV, str(inside))
    config = tmp_path / "amazon.json"
    config.write_text(json.dumps(_raw_settings(_list("a", 2))), encoding="utf-8")
    site = Site(load_settings(config))

    assert collect_amazon_lists_command(config, today=WEDNESDAY, now=lambda: CAPTURED, fetch=site) == 2

    assert json.loads(capsys.readouterr().out)["reason_code"] == "amazon_history_location_refused"
    assert site.calls == []
    assert not inside.exists()


@pytest.mark.parametrize("target_exists", [False, True], ids=["dangling link", "link to a file"])
def test_a_history_file_linked_into_the_review_page_is_refused(
    target_exists: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    review_page = tmp_path / "review-page"
    review_page.mkdir()
    monkeypatch.setattr("autoscout.review_page.REVIEW_PAGE_DIR", review_page)
    target = review_page / "history.sqlite3"
    if target_exists:
        target.write_bytes(b"")
    link = tmp_path / "lists" / "history.sqlite3"
    link.parent.mkdir()
    link.symlink_to(target)

    with pytest.raises(HistoryError) as refused:
        AmazonListHistory(link)

    assert refused.value.reason_code == "amazon_history_location_refused"
    assert target.exists() is target_exists
    assert not target_exists or target.read_bytes() == b""


def test_a_history_directory_reached_through_a_link_inside_the_review_page_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    review_page = tmp_path / "review-page"
    review_page.mkdir()
    monkeypatch.setattr("autoscout.review_page.REVIEW_PAGE_DIR", review_page)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (review_page / "lists").symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(HistoryError) as refused:
        AmazonListHistory(review_page / "lists" / "history.sqlite3")

    assert refused.value.reason_code == "amazon_history_location_refused"
    assert list(elsewhere.iterdir()) == []


def _unusable_by_a_file_in_the_way(tmp_path: Path) -> Path:
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")
    return blocker / "amazon-lists"


def _unusable_by_a_file_that_is_no_database(tmp_path: Path) -> Path:
    directory = tmp_path / "amazon-lists"
    directory.mkdir()
    (directory / "history.sqlite3").write_bytes(b"this is not a database, " * 100)
    return directory


def _unusable_by_a_directory_link_to_itself(tmp_path: Path) -> Path:
    loop = tmp_path / "amazon-lists"
    loop.symlink_to(loop)
    return loop


def _unusable_by_a_file_link_to_itself(tmp_path: Path) -> Path:
    directory = tmp_path / "amazon-lists"
    directory.mkdir()
    (directory / "history.sqlite3").symlink_to(directory / "history.sqlite3")
    return directory


@pytest.mark.parametrize(
    "unusable",
    [
        _unusable_by_a_file_in_the_way,
        _unusable_by_a_file_that_is_no_database,
        _unusable_by_a_directory_link_to_itself,
        _unusable_by_a_file_link_to_itself,
    ],
    ids=["a file in the directory's place", "a file that is no database", "a looping directory", "a looping file"],
)
def test_a_history_that_cannot_be_opened_stops_the_command_before_any_request(
    unusable: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv(HISTORY_DIR_ENV, str(unusable(tmp_path)))
    config = tmp_path / "amazon.json"
    config.write_text(json.dumps(_raw_settings(_list("a", 2))), encoding="utf-8")
    site = Site(load_settings(config))

    assert collect_amazon_lists_command(config, today=WEDNESDAY, now=lambda: CAPTURED, fetch=site) == 2

    assert json.loads(capsys.readouterr().out)["reason_code"] == "amazon_history_unusable"
    assert site.calls == []


def test_a_history_that_breaks_mid_pass_fails_the_later_list_and_still_reports_the_stored_one(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    directory = tmp_path / "amazon-lists"
    monkeypatch.setenv(HISTORY_DIR_ENV, str(directory))
    config = tmp_path / "amazon.json"
    config.write_text(json.dumps(_raw_settings(_list("a", 2), _list("b", 77))), encoding="utf-8")
    settings = load_settings(config)
    site = Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", PAGE_1, PAGE_2)

    def fetch(url: str, allowance_seconds: float) -> Mapping[str, Any]:
        if url == settings.page_url(settings.lists[1], 2):
            (directory / "history.sqlite3").write_bytes(b"this is not a database, " * 100)
        return site(url)

    code = collect_amazon_lists_command(
        config, today=WEDNESDAY, now=lambda: CAPTURED, fetch=fetch, pause=lambda _: None
    )

    report = json.loads(capsys.readouterr().out)
    assert code == 0
    assert (report["status"], report["lists_stored"], report["positions_stored"]) == ("stored", 1, 100)
    assert report["failures"] == [{"list_id": "b", "reason_code": "amazon_history_unusable"}]


def test_the_same_pages_and_clock_give_byte_identical_history_answers(tmp_path: Path) -> None:
    settings = _settings(_list("a", 2), _list("b", 77))
    answers = []
    for name in ("one", "two"):
        history = AmazonListHistory(tmp_path / name / "history.sqlite3")
        _pass(settings, Site(settings).serve("a", PAGE_1, PAGE_2).serve("b", PAGE_1, PAGE_2), history)
        answers.append(
            [
                _answer(history.snapshot("amazon.com", list_id, WEDNESDAY))
                + str(history.newest_snapshot_date("amazon.com", list_id))
                + json.dumps(asdict(history.list_status("amazon.com", list_id)), default=str, sort_keys=True)
                for list_id in ("a", "b")
            ]
            + [json.dumps(asdict(history.last_pass() or {}), default=str, sort_keys=True)]
        )
    assert answers[0] == answers[1]


# --- The configuration and the command -----------------------------------------------------


def test_the_shipped_configuration_names_ten_lists_two_a_night_from_tuesday_to_saturday() -> None:
    settings = load_settings(SHIPPED_CONFIG)
    nights = sorted(listing.weekday for listing in settings.lists)
    assert nights == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5]
    assert {listing.marketplace for listing in settings.lists} == {"amazon.com"}
    assert settings.pause_seconds == 90


@pytest.mark.parametrize(
    "change",
    [
        lambda raw: raw["lists"][0].update(weekday="someday"),
        lambda raw: raw["lists"].append(dict(raw["lists"][0], category_number=77)),
        lambda raw: raw["lists"][0].pop("heading"),
        lambda raw: raw["lists"][0].update(marketplace="amazon.it"),
        lambda raw: raw.update(colour="blue"),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.example.com/{category}/{page}"
        ),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.amazon.com/zgbs/books/{category}/?pg={page}{"
        ),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.amazon.com/zgbs/books/{category:q}/?pg={page}"
        ),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.amazon.com/dp/{category}?pg={page}"
        ),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.amazon.com/zgbs/books/{category}{page}/?pg=1"
        ),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.amazon.com/zgbs/books/{category}/{page}"
        ),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.amazon.com:8443/zgbs/books/{category}/?pg={page}"
        ),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.amazon.com/dp/0451524934/zgbs/books/{category}/?pg={page}"
        ),
        lambda raw: raw["marketplaces"]["amazon.com"].update(
            page_url_template="https://www.amazon.com/best-sellers/zgbs/books/{category}/dp/0451524934?pg={page}"
        ),
        lambda raw: raw.update(pause_seconds=1e309),
        lambda raw: raw.update(request_timeout_seconds=1e309),
        lambda raw: raw.update(pause_seconds=float("nan")),
        lambda raw: raw["lists"][0].update(marketplace=["amazon.com"]),
        lambda raw: raw["lists"][0].update(marketplace={"name": "amazon.com"}),
    ],
    ids=[
        "unknown weekday",
        "duplicate id",
        "missing field",
        "unconfigured marketplace",
        "unknown key",
        "foreign host",
        "unmatched brace",
        "bad format spec",
        "product page path",
        "page in the category",
        "page outside the query",
        "another port",
        "list route inside a product route",
        "segment after the category",
        "infinite pause",
        "infinite timeout",
        "pause not a number",
        "marketplace a list",
        "marketplace an object",
    ],
)
def test_an_invalid_configuration_is_refused(change: Any) -> None:
    raw = _raw_settings(_list("a", 2))
    change(raw)
    with pytest.raises(AmazonListsConfigError) as refused:
        settings_from_mapping(raw)
    assert refused.value.reason_code == "amazon_config_invalid"


def _command(tmp_path: Path, site_pages: dict[str, tuple[Any, ...]]) -> tuple[int, Site]:
    config = tmp_path / "amazon.json"
    config.write_text(json.dumps(_raw_settings(_list("a", 2), _list("b", 77))), encoding="utf-8")
    site = Site(load_settings(config))
    for list_id, pages in site_pages.items():
        site.serve(list_id, *pages)
    return collect_amazon_lists_command(
        config, today=WEDNESDAY, now=lambda: CAPTURED, fetch=site, pause=lambda _: None
    ), site


def test_the_command_exits_zero_when_a_list_was_stored_and_prints_counts_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _ = _command(tmp_path, {"a": (PAGE_1, PAGE_2), "b": (PAGE_1.replace("Biographies</h1>", "History</h1>"),)})

    output = capsys.readouterr().out
    assert code == 0
    report = json.loads(output)
    assert report["status"] == "stored"
    assert (report["lists_stored"], report["lists_failed"], report["positions_stored"]) == (
        1,
        {"amazon_wrong_heading": 1},
        100,
    )
    stored = open_history().snapshot("amazon.com", "a", WEDNESDAY)
    assert stored is not None
    for position in stored.positions:
        for text in (position.title, position.author):
            assert not text or text not in output


def test_the_command_exits_two_when_a_list_was_missing_and_none_was_stored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, site = _command(tmp_path, {"a": ({"body": BOT_CHECK},), "b": (PAGE_1, PAGE_2)})

    assert code == 2
    report = json.loads(capsys.readouterr().out)
    assert (report["status"], report["lists_failed"]) == ("not_stored", {"amazon_refused": 2})
    assert len(site.calls) == 1


def test_the_command_exits_zero_when_no_list_was_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _command(tmp_path, {"a": (PAGE_1, PAGE_2), "b": (PAGE_1, PAGE_2)})[0] == 0
    capsys.readouterr()

    code, site = _command(tmp_path, {})

    assert code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "nothing_missing"
    assert site.calls == []

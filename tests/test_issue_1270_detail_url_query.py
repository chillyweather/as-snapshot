"""Issue #1270: the query is part of a ranking detail URL.

A retailer may name its books only in the query (``/book.aspx?ItemId=1`` and
``?ItemId=2``). Each such URL is its own page through the whole detail route,
and a page for one query value never stands in for another.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from autoscout.extraction_completeness import capture_listing_row_count
from autoscout.ranking_detail_route import RankingDetailRoute
from autoscout.source_collectors import CollectorRunError
from autoscout.source_collectors import fetch_agent_source_page
from autoscout.source_collectors.agent_model_input import model_bounded_page_data
from autoscout.source_collectors.base import extraction_contract_violation
from autoscout.source_feasibility import FeasibilityVerdict
from autoscout.source_feasibility import evaluate_ranking_table_feasibility
from autoscout.source_page_identity import ranking_detail_fetch_plan
from autoscout.source_page_identity import ranking_mention_is_grounded
from autoscout.source_page_identity import validate_ranking_detail_pages
from autoscout.source_proposals import normalize_source_identity
from tests.door_fakes import DoorSeam

# The list page shares the detail pages' path, so only the query separates them.
LIST_URL = "https://example.test/book.aspx?List=656"
PERIOD = "2026-08-17 - 2026-08-24"
REFERENCE_DATE = date(2026, 8, 24)
ISBNS = {1: "9780306406157", 2: "9780140328721", 3: "9781861972712"}


def _url(index: int) -> str:
    return f"https://example.test/book.aspx?ItemId={index}"


def _source(**overrides: Any) -> dict[str, Any]:
    source: dict[str, Any] = {
        "name": "Synthetic query detail ranking",
        "family": "bestseller/ranking",
        "url": LIST_URL,
        "active": True,
        "access_status": "open",
        "check_frequency": "weekly",
        "language": "en",
        "contract_family": "ranking-table",
        "metadata_ranking_table": True,
        "ranking_row_selector": ".row",
        "ranking_rank_source": "selector",
        "ranking_rank_selector": ".rank",
        "ranking_title_selector": ".title",
        "ranking_author_selector": ".author",
        "ranking_category_marker": "Adult nonfiction",
        "ranking_reporting_period_pattern": rf"(?P<period>{PERIOD})",
        "ranking_reporting_period_date_format": "%Y-%m-%d",
        "ranking_reporting_period_max_age_days": 14,
        "ranking_expected_raw_row_count": len(ISBNS),
        "ranking_evidence_url": "detail_page",
        "expected_page_heading": f"Adult nonfiction {PERIOD}",
        "visible_title_selector": ".heading",
        "expected_signal_strength": "top ranking",
        "eligible_candidate_category": "adult nonfiction",
        "adult_nonfiction_exclusions": [],
        "ranking_detail_link_selector": ".detail-link",
        "ranking_detail_url_pattern": r"https://(www\.)?example\.test/book\.aspx\?ItemId=[0-9]+(#.*)?",
        "ranking_detail_scope_selector": ".product-detail",
        "ranking_detail_max_pages": len(ISBNS),
        "ranking_detail_max_failed_pages": 1,
        "ranking_detail_fields": ["isbn", "category"],
        "ranking_detail_identifier_selector": ".isbn",
        "ranking_detail_identifier_pattern": r"ISBN:\s*(?P<identifier>97[89][0-9-]{10,20})",
        "ranking_detail_category_selector": ".category",
        "ranking_detail_category_pattern": r"Category:\s*(?P<category>[^<]+)",
        "ranking_detail_category_allowlist": ["History"],
    }
    source.update(overrides)
    return source


def _list_html(urls: dict[int, str] | None = None) -> str:
    links = {index: _url(index) for index in ISBNS} | (urls or {})
    rows = "".join(
        f'<div class="row"><span class="rank">{index}</span><span class="title">Book {index}</span>'
        f'<span class="author">Author {index}</span><a class="detail-link" href="{link}">Details</a></div>'
        for index, link in links.items()
    )
    return f'<h1 class="heading">Adult nonfiction {PERIOD}</h1>{rows}'


def _detail_html(index: int, category: str = "History") -> str:
    return (
        f'<div class="product-detail"><span class="isbn">ISBN: {ISBNS[index]}</span>'
        f'<span class="category">Category: {category}</span></div>'
    )


def _detail_page(index: int, *, category: str = "History", **overrides: str) -> dict[str, str]:
    url = _url(index)
    return {
        "source_page": url,
        "detail_url": url,
        "resolved_url": url,
        "html": _detail_html(index, category),
        **overrides,
    }


def _page(pages: list[dict[str, str]] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "source_page": LIST_URL,
        "resolved_url": LIST_URL,
        "html": _list_html(),
        "detail_pages": [_detail_page(index) for index in ISBNS] if pages is None else pages,
        **extra,
    }


def _skip(index: int) -> dict[str, str]:
    return {"rank": str(index), "title": f"Book {index}", "detail_url": _url(index), "reason": "HTTP 500"}


def _grounded(index: int, *, evidence_url: str = "", isbn: str = "", pages: list[dict[str, str]] | None = None) -> bool:
    return ranking_mention_is_grounded(
        _list_html(),
        title=f"Book {index}",
        primary_authors=[f"Author {index}"],
        isbn=isbn or ISBNS[index],
        current_rank=str(index),
        source_week=PERIOD,
        ranking_source=_source(),
        detail_pages=list(_page(pages)["detail_pages"]),
        evidence_url=evidence_url or _url(index),
        candidate_category="Adult nonfiction",
    )


def _feasibility(source: dict[str, Any], html: str, pages: list[dict[str, str]]) -> FeasibilityVerdict:
    return evaluate_ranking_table_feasibility(
        source,
        head_status=200,
        get_status=200,
        resolved_url=source["url"],
        source_page=source["url"],
        html=html,
        reference_date=REFERENCE_DATE,
        detail_pages=pages,
    )


# --- The comparison itself ----------------------------------------------------


@pytest.mark.parametrize(
    "spelling",
    [
        "https://example.test/book.aspx?ItemId=1#reviews",
        "https://EXAMPLE.test/book.aspx?ItemId=1",
        "https://www.example.test/book.aspx?ItemId=1",
        "https://example.test/book.aspx/?ItemId=1",
    ],
)
def test_the_fragment_host_case_www_and_trailing_slash_are_still_ignored(spelling: str) -> None:
    assert RankingDetailRoute.same_url(spelling, _url(1))
    assert _grounded(1, evidence_url=spelling)
    _rows, error = ranking_detail_fetch_plan(
        _source(ranking_detail_url_pattern=r".*"), _list_html({1: _url(1), 2: spelling})
    )
    assert error == "ranking rows contain duplicate detail URL"


def test_a_different_query_is_a_different_detail_url() -> None:
    assert not RankingDetailRoute.same_url(_url(1), _url(2))
    assert not RankingDetailRoute.same_url(_url(1), "https://example.test/book.aspx")


def test_an_unparseable_url_still_matches_nothing() -> None:
    assert not RankingDetailRoute.same_url_safely("https://[broken?ItemId=1", _url(1))
    error = validate_ranking_detail_pages(
        _source(),
        _page(
            [_detail_page(1), _detail_page(3)],
            detail_pages_skipped=[{**_skip(2), "detail_url": "https://[broken?ItemId=2"}],
        ),
    )
    assert error == "ranking detail skipped page does not match a surviving ranking row"


def test_source_identity_still_drops_the_query() -> None:
    assert normalize_source_identity(_url(1)) == normalize_source_identity(_url(2))


# --- Row uniqueness and the fetch plan ----------------------------------------


def test_rows_that_differ_only_in_the_query_pass_the_fetch_plan() -> None:
    rows, error = ranking_detail_fetch_plan(_source(), _list_html())
    assert error == ""
    assert [row.detail_url for row in rows] == [_url(index) for index in ISBNS]


def test_two_rows_with_the_same_url_including_the_query_are_rejected() -> None:
    markup = _list_html({2: _url(1)})
    rows, error = ranking_detail_fetch_plan(_source(), markup)
    assert rows == []
    assert error == "ranking rows contain duplicate detail URL"
    assert validate_ranking_detail_pages(_source(), _page(html=markup)) == error
    assert not _feasibility(_source(), markup, []).accepted


# --- Live fetch ---------------------------------------------------------------


class _Response:
    def __init__(self, url: str, body: str) -> None:
        self._url = url
        self._body = body.encode("utf-8")
        self.headers: dict[str, str] = {}

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def geturl(self) -> str:
        return self._url

    def getheader(self, _name: str, _default: str = "") -> str:
        return ""


def _fetch(
    monkeypatch: pytest.MonkeyPatch, source: dict[str, Any], redirects: dict[int, int] | None = None
) -> dict[str, Any]:
    def opener(request: Any, timeout: float) -> _Response:
        url = request.full_url
        if url == LIST_URL:
            return _Response(url, _list_html())
        index = int(url.rsplit("=", 1)[1])
        index = (redirects or {}).get(index, index)
        return _Response(_url(index), _detail_html(index))

    DoorSeam(monkeypatch).opener(opener)
    page, _debug = fetch_agent_source_page(Path("."), Path("."), source, reference_date=REFERENCE_DATE)
    return page


def test_the_fetch_binds_each_row_to_its_own_page(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _fetch(monkeypatch, _source())
    assert [item["detail_url"] for item in page["detail_pages"]] == [_url(index) for index in ISBNS]
    assert all(ISBNS[index] in item["html"] for index, item in zip(ISBNS, page["detail_pages"], strict=True))


def test_a_fetch_redirected_to_another_query_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    source = _source()
    source.pop("ranking_detail_max_failed_pages")
    with pytest.raises(CollectorRunError, match="resolved to a different linked URL"):
        _fetch(monkeypatch, source, redirects={2: 1})


def test_a_tolerated_redirect_to_another_query_skips_only_its_own_row(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _fetch(monkeypatch, _source(), redirects={2: 1})
    assert [item["detail_url"] for item in page["detail_pages_skipped"]] == [_url(2)]
    assert [item["detail_url"] for item in page["detail_pages"]] == [_url(1), _url(3)]


# --- Detail evidence and skipped pages ----------------------------------------


def test_detail_evidence_is_valid_when_each_page_matches_its_row() -> None:
    assert validate_ranking_detail_pages(_source(), _page()) == ""


@pytest.mark.parametrize(
    ("second_page", "expected"),
    [
        (_detail_page(3), "detail_url does not match its list row"),
        (_detail_page(2, resolved_url=_url(3)), "redirected or resolved to a different URL"),
        (_detail_page(2, resolved_url="https://example.test/book.aspx"), "redirected or resolved to a different URL"),
        (_detail_page(2, source_page=_url(3)), "source_page must be the requested detail URL"),
    ],
)
def test_detail_evidence_for_another_query_is_rejected(second_page: dict[str, str], expected: str) -> None:
    error = validate_ranking_detail_pages(_source(), _page([_detail_page(1), second_page, _detail_page(3)]))
    assert expected in error


def test_a_skipped_page_names_only_its_own_row() -> None:
    skipped = [_skip(2)]
    assert (
        validate_ranking_detail_pages(
            _source(), _page([_detail_page(1), _detail_page(3)], detail_pages_skipped=skipped)
        )
        == ""
    )
    error = validate_ranking_detail_pages(
        _source(), _page([_detail_page(1), _detail_page(2)], detail_pages_skipped=skipped)
    )
    assert "detail_url does not match its list row" in error


def test_a_skip_for_an_unlisted_query_matches_no_row() -> None:
    error = validate_ranking_detail_pages(
        _source(),
        _page([_detail_page(1), _detail_page(3)], detail_pages_skipped=[{**_skip(2), "detail_url": _url(9)}]),
    )
    assert error == "ranking detail skipped page does not match a surviving ranking row"


def test_the_model_input_drops_only_the_skipped_row() -> None:
    page = _page([_detail_page(1), _detail_page(3)], detail_pages_skipped=[_skip(2)])
    bounded, _debug = model_bounded_page_data(page, 120_000, source=_source())
    assert "Book 2" not in bounded["html"]
    assert "Book 1" in bounded["html"]
    assert "Book 3" in bounded["html"]


# --- Feasibility --------------------------------------------------------------


def test_feasibility_reads_each_row_from_its_own_page() -> None:
    pages = [_detail_page(1), _detail_page(2, category="Novels"), _detail_page(3)]
    verdict = _feasibility(_source(), _list_html(), pages)
    assert verdict.accepted, verdict.reason
    assert [(sample.url, sample.identifier) for sample in verdict.samples] == [
        (_url(1), ISBNS[1]),
        (_url(3), ISBNS[3]),
    ]


def test_feasibility_without_detail_pages_keys_rows_by_the_full_url() -> None:
    verdict = _feasibility(_source(), _list_html(), [])
    assert verdict.accepted, verdict.reason
    assert [sample.url for sample in verdict.samples] == [_url(index) for index in ISBNS]


# --- Completeness counting ----------------------------------------------------


def test_completeness_counts_each_row_from_its_own_page() -> None:
    pages = [_detail_page(1), _detail_page(2, category="Novels"), _detail_page(3)]
    assert capture_listing_row_count(_source(), _page(pages)) == 2


def test_completeness_never_counts_a_row_from_another_rows_page() -> None:
    assert capture_listing_row_count(_source(), _page([_detail_page(1)])) == 1


# --- Grounding ----------------------------------------------------------------


@pytest.mark.parametrize("index", list(ISBNS))
def test_a_mention_is_grounded_in_its_own_page(index: int) -> None:
    assert _grounded(index)


def test_a_page_for_another_query_never_grounds_a_row() -> None:
    # The evidence URL names another row's page.
    assert not _grounded(1, evidence_url=_url(2))
    assert not _grounded(1, evidence_url=_url(2), isbn=ISBNS[2])
    # The row's own page carries another ISBN than the one claimed.
    assert not _grounded(1, isbn=ISBNS[2])
    # The row's own page was not captured, so another page cannot stand in.
    assert not _grounded(1, pages=[_detail_page(2)], isbn=ISBNS[2])
    assert not _grounded(1, pages=[_detail_page(2, html=_detail_html(1))])


@pytest.mark.parametrize("field", ["source_page", "detail_url", "resolved_url"])
def test_a_page_with_one_url_of_another_query_never_grounds_a_row(field: str) -> None:
    assert not _grounded(1, pages=[_detail_page(1, **{field: _url(2)})])


def _entry(index: int, **overrides: Any) -> dict[str, Any]:
    return {
        "title": f"Book {index}",
        "primary_authors": [f"Author {index}"],
        "isbn": ISBNS[index],
        "current_rank": str(index),
        "source_week": PERIOD,
        "source_url": LIST_URL,
        "evidence_url": _url(index),
        "signal_type": "bestseller/ranking",
        "signal_strength": "top ranking",
        "evidence_note": "Ranked in the configured weekly table.",
        "candidate_category": "Adult nonfiction",
        **overrides,
    }


def test_the_contract_accepts_a_detail_page_that_shares_the_list_path() -> None:
    entry = _entry(2)
    assert extraction_contract_violation(entry, entry, _source(), _page()) == ""


def test_the_contract_still_rejects_the_list_page_as_evidence() -> None:
    # A row may link to the list page itself; it is never its own detail page.
    source = _source(ranking_detail_url_pattern=r".*")
    page = _page(
        [_detail_page(1), _detail_page(2, source_page=LIST_URL, detail_url=LIST_URL, resolved_url=LIST_URL)],
        html=_list_html({2: LIST_URL}),
    )
    for evidence_url in (LIST_URL, LIST_URL + "#top"):
        entry = _entry(2, evidence_url=evidence_url)
        assert (
            extraction_contract_violation(entry, entry, source, page)
            == "ranking table evidence_url must be the linked detail page"
        )


def test_the_contract_rejects_another_rows_detail_page_as_evidence() -> None:
    entry = _entry(1, evidence_url=_url(2), isbn=ISBNS[2])
    assert "not grounded" in extraction_contract_violation(entry, entry, _source(), _page())

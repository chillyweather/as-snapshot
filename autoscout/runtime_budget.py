"""Shared weekly source-processing runtime defaults.

The extraction constants separate inactivity detection from absolute safety and
portfolio scheduling.
"""

from collections.abc import Iterable
from collections.abc import Mapping
from typing import Any

from autoscout.host_policy import committed_policy
from autoscout.list_page_run import LIST_PAGE_MAX_PAGES_FIELD
from autoscout.list_page_run import LIST_PAGE_MAX_RUN_ALLOWANCE_SECONDS
from autoscout.list_page_run import LIST_PAGE_REQUEST_DELAY_FIELD
from autoscout.list_page_run import validate_list_page_run_declaration
from autoscout.ranking_detail_route import (
    CAPTURE_DETAIL_PAGE_ALLOWANCE_SECONDS as CAPTURE_DETAIL_PAGE_ALLOWANCE_SECONDS,
)
from autoscout.ranking_detail_route import RankingDetailRoute
from autoscout.ranking_identity import ranking_identity_declared
from autoscout.ranking_request import ranking_request_from_source

CAPTURE_RUNTIME_BUDGET_SECONDS = 150
CAPTURE_SOURCE_TIMEOUT_SECONDS = 10
# A source whose one capture attempt timed out, or was rate-limited with a
# Retry-After inside the stage budget, gets exactly one more attempt with this
# socket ceiling (issue #1005). The stage budget and finalization reserve are unchanged.
CAPTURE_SOURCE_RETRY_TIMEOUT_SECONDS = 30
PORTFOLIO_RUNTIME_BUDGET_SECONDS = 1800
CODEX_TIMEOUT_SECONDS = 180
# One bounded scheduling segment admits work for at most one portfolio budget.
SEGMENT_BUDGET_SECONDS = PORTFOLIO_RUNTIME_BUDGET_SECONDS
# One subprocess has this absolute emergency ceiling, regardless of progress.
CODEX_ABSOLUTE_CEILING_SECONDS = PORTFOLIO_RUNTIME_BUDGET_SECONDS
# Recognized structured Codex events renew this inactivity lease.
CODEX_NO_PROGRESS_TIMEOUT_SECONDS = CODEX_TIMEOUT_SECONDS
# One configured weekly operation may spend at most two hours in total.
WEEKLY_OPERATION_CEILING_SECONDS = 7200
# The Kirkus pass the weekly run starts before capture may spend at most this
# long (issue #816). A pass of the onboarded declaration is at most 80 requests
# twenty seconds apart, about half an hour; a pass that reaches this allowance
# stops and the next one continues, so the stages after it keep their time.
KIRKUS_PASS_RUNTIME_BUDGET_SECONDS = 2400
# The PM deals pass the weekly run starts before capture may spend at most this
# long (issue #946). A pass reads about a week of daily emails, a few seconds of
# IMAP; at this allowance it fetches no further message and keeps what it read.
PM_PASS_RUNTIME_BUDGET_SECONDS = 300
# The PW issue pass the weekly run starts before capture may start no new issue
# after this long (issue #956). One issue is a 90-270 MB PDF and a minute or two
# of parsing; an issue already started finishes, bounded by its socket timeouts.
PW_PASS_RUNTIME_BUDGET_SECONDS = 900
# Reserve this fixed time for finalization and recovery after extraction.
FINALIZATION_RESERVE_SECONDS = 600
# Production retries must retain this exact portfolio headroom.
RETRY_HEADROOM_SECONDS = 180.0


def declared_detail_page_allowance(source: Mapping[str, Any]) -> float:
    """Return what one source's declared detail route is allowed to cost.

    One rule, stated once.  The stage budget and the per-source allowance both
    grow by a declared route's pages at the same per-page allowance, and
    computing that surcharge in one place is what keeps the two bounds from
    drifting apart.  The allowance is the route's own declaration, or
    ``CAPTURE_DETAIL_PAGE_ALLOWANCE_SECONDS`` when it declares none (issue
    #1281).  A source without a declared route costs nothing extra.
    """
    route = RankingDetailRoute.from_source(source)
    if route is None:
        return 0.0
    return route.max_pages * route.page_allowance_seconds


def declared_extra_request_count(source: Mapping[str, Any]) -> int:
    """Return how many page fetches past the first one source declares.

    Capture holds a source to one wall clock across every request it makes,
    so every declared request shape has to be paid for out of that clock.
    Seven declarations fetch whole pages beyond the first, and each is read
    from the declaration that causes it: a bounded paging sequence walks its
    declared pages, an identity route adds one plain GET, an Amazon Charts
    source reads the landing page before the dated chart, a Perlentaucher
    digest reads one dated page per day after its index, and an exact book
    list's page run reads up to its page cap; a live Nonfiction.fr collection
    reads up to its item limit of review pages after its feed, and a BookInfo
    capture its week options and its ranking (#1395).  A declared detail route is
    counted separately, at its own measured per-page allowance, and the
    waits of a page run are added by ``declared_request_allowance``.

    Counting them here is what keeps a source that declares its pages under
    a key other than the detail route from failing closed the first week its
    pages are slow (issue #717 review).
    """
    request = ranking_request_from_source(source)
    extra = request.max_pages - 1 if request.is_paged else 0
    if ranking_identity_declared(source):
        extra += 1
    if source.get("amazon_charts_weekly") is True:
        extra += 1
    if declared_list_page_run(source):
        # A declared page run fetches up to its cap, the page that ends it included (Issue #1306).
        extra += int(source[LIST_PAGE_MAX_PAGES_FIELD]) - 1
    if str(source.get("contract_family", "")).strip().casefold() == "json-book-list" and source.get(
        "json_book_list_detail_url"
    ):
        # The detail file is a second request after the index (Issue #1337).
        extra += 1
    daily_pages = source.get("perlentaucher_max_daily_pages")
    if str(source.get("contract_family", "")).strip().casefold() == "perlentaucher-daily-digest" and (
        type(daily_pages) is int and daily_pages > 0
    ):
        extra += daily_pages
    extra += _nonfiction_fr_review_pages(source)
    if str(source.get("contract_family", "")).strip().casefold() == "bookinfo-weekly-json":
        from autoscout.bookinfo_ranking import MAX_CAPTURE_REQUESTS

        # Its week options (one or two months) and its ranking, read in place of the source URL (#1395).
        extra += MAX_CAPTURE_REQUESTS - 1
    return extra


NONFICTION_FR_LIVE_METHOD = "nonfiction-fr-rss-live"


def _nonfiction_fr_item_limit(source: Mapping[str, Any]) -> int:
    """A live Nonfiction.fr collection's item limit, or 0 for another source or a limit the collector refuses."""
    if str(source.get("extraction_method", "")).strip().lower() != NONFICTION_FR_LIVE_METHOD:
        return 0
    from autoscout.source_collectors.base import CollectorRunError
    from autoscout.source_collectors.nonfiction_fr import nonfiction_fr_max_new_items

    try:
        return nonfiction_fr_max_new_items(source)
    except CollectorRunError:
        return 0


def _nonfiction_fr_review_pages_cost(source: Mapping[str, Any], pages: int) -> float:
    """What *pages* review pages after the feed cost: a request's allowance and the host's pause before each."""
    entry = committed_policy().entry_for_url(str(source.get("url", "")))
    delay = entry.min_delay_seconds if entry is not None and not entry.refused else 0.0
    return pages * (CAPTURE_SOURCE_TIMEOUT_SECONDS + delay)


def validate_nonfiction_fr_item_limit(source: Mapping[str, Any]) -> str:
    """Return why a live Nonfiction.fr collection's item limit is too large for the runtime budget, or ``""`` (#1395).

    The ceiling is a page run's (``LIST_PAGE_MAX_RUN_ALLOWANCE_SECONDS``): the
    review pages after the feed, each at a request's allowance plus the
    host's pause, may cost at most that much capture time.
    """
    pages = _nonfiction_fr_item_limit(source)
    cost = _nonfiction_fr_review_pages_cost(source, pages)
    if cost > LIST_PAGE_MAX_RUN_ALLOWANCE_SECONDS:
        return (
            f"max_new_items_per_run {pages} needs {cost:g} seconds of capture time for its review pages; "
            f"the runtime budget allows at most {LIST_PAGE_MAX_RUN_ALLOWANCE_SECONDS}"
        )
    return ""


def _nonfiction_fr_review_pages(source: Mapping[str, Any]) -> int:
    """The review pages a live Nonfiction.fr collection reads after its feed, at most its item limit (#1395).

    A limit the collector refuses fails the source before any review page, and
    one above the runtime budget's ceiling is refused by config validation, as
    a page run's is, so either counts none.
    """
    if validate_nonfiction_fr_item_limit(source):
        return 0
    return _nonfiction_fr_item_limit(source)


def declared_request_allowance(source: Mapping[str, Any], request_allowance_seconds: float) -> float:
    """Return what one source's declarations cost beyond a single page fetch.

    One rule, stated once.  Every declared page fetch past the first costs
    the allowance one bounded request is held to, and a declared detail route
    costs its own measured per-page allowance on top; the stage budget and
    the per-source allowance both grow by this same sum, which is what keeps
    the two bounds from drifting apart.
    """
    extra_requests = declared_extra_request_count(source) * request_allowance_seconds
    return (
        extra_requests
        + declared_detail_page_allowance(source)
        + declared_list_page_delay_allowance(source)
        + declared_json_book_list_delay_allowance(source)
        + declared_host_policy_delay_allowance(source)
    )


def declared_list_page_run(source: Mapping[str, Any]) -> bool:
    """Say whether *source* declares a page run the capture will walk (Issue #1306).

    An invalid declaration is refused by config validation and fails its own
    source at fetch time, so the budget counts only a valid one.
    """
    return (
        LIST_PAGE_MAX_PAGES_FIELD in source
        and LIST_PAGE_REQUEST_DELAY_FIELD in source
        and not validate_list_page_run_declaration(source)
    )


def declared_list_page_delay_allowance(source: Mapping[str, Any]) -> float:
    """Return the declared waits of a page run: one delay before every request after the first."""
    if not declared_list_page_run(source):
        return 0.0
    return float((int(source[LIST_PAGE_MAX_PAGES_FIELD]) - 1) * int(source[LIST_PAGE_REQUEST_DELAY_FIELD]))


def declared_json_book_list_delay_allowance(source: Mapping[str, Any]) -> float:
    """Return the declared wait of a JSON book list before its detail request (Issue #1337)."""
    delay = source.get("json_book_list_request_delay_seconds")
    if (
        str(source.get("contract_family", "")).strip().casefold() != "json-book-list"
        or not source.get("json_book_list_detail_url")
        or type(delay) is not int
        or delay < 1
    ):
        return 0.0
    return float(delay)


# An Amazon Charts source reads its landing page, then the dated chart: two requests.
AMAZON_CHARTS_REQUESTS = 2


def declared_requests_after_first(source: Mapping[str, Any]) -> int:
    """Return how many requests one capture of *source* may send after its first.

    The page fetches ``declared_extra_request_count`` counts, and one detail
    page per row up to a declared detail route's cap. Each of them is a
    request to the source's own host: a detail route's pages and a
    Perlentaucher digest's daily pages are on the source's host, and a
    Nonfiction.fr review page on another host is dropped unread.
    """
    route = RankingDetailRoute.from_source(source)
    return declared_extra_request_count(source) + (route.max_pages if route is not None else 0)


def _declared_delay_per_request(source: Mapping[str, Any]) -> float:
    """The delay a source already declares before each of its requests after the first, and is paid for."""
    if declared_list_page_run(source):
        return float(int(source[LIST_PAGE_REQUEST_DELAY_FIELD]))
    if declared_json_book_list_delay_allowance(source):
        return declared_json_book_list_delay_allowance(source)
    return 0.0


def declared_host_policy_delay_allowance(source: Mapping[str, Any]) -> float:
    """Return the Host Policy waits between one source's own requests (#1393, #1395).

    The Web Door keeps the ``min_delay_seconds`` of the source host's entry
    between any two requests to it, from the end of one to the start of the
    next, so a source pays one entry delay before every request after its
    first (``declared_requests_after_first``): the same scaling as a page
    run's declared delay (``declared_list_page_delay_allowance``). A source
    that already declares a delay is paid for it there, so here it pays only
    what the table asks above it, per request. The wait for another
    collector's request before the first is not paid from this allowance. A
    source on a host without an entry, or on a refused one, pays nothing here.
    """
    entry = committed_policy().entry_for_url(str(source.get("url", "")))
    if entry is None or entry.refused:
        return 0.0
    above_declared = max(0.0, float(entry.min_delay_seconds) - _declared_delay_per_request(source))
    return declared_requests_after_first(source) * above_declared


def capture_source_allowance_for(source: Mapping[str, Any], socket_timeout_seconds: float) -> float:
    """Return the wall-clock allowance one source's capture may spend.

    The clamped per-source timeout covers a source that fetches one page.
    Every page a source declares beyond that first one - a paging sequence,
    an identity route, an Amazon Charts landing page - is a further bounded
    request held to the same clamped timeout, so the allowance grows by one
    such timeout for each of them.  A declared detail route fetches one page
    per row up to its declared cap and grows the allowance by that
    declaration at the per-page allowance the stage budget uses.  A 100-page
    detail route that declares no allowance of its own is therefore bounded by
    310 seconds rather than by 10 on a host without a Host Policy entry, plus
    the entry's pause before each page on a host with one (410 for Cúspide,
    #1395), a four-page ranking that also declares an identity route by 50,
    and a source that declares one page keeps precisely the bound it had.

    Raising a declared route's bound above the flat per-source ceiling is a
    deliberate product decision taken in review of issue #717, whose original
    text kept that ceiling out of scope and accepted that a legitimate
    100-page source would fail closed every week instead.

    Like the stage budget, this is a pure function of configuration: it reads
    no clock and makes no request.  The caller still clamps the result to the
    stage budget it has left, so a late source cannot overrun the stage.
    """
    return socket_timeout_seconds + declared_request_allowance(source, socket_timeout_seconds)


def capture_runtime_budget_for(sources: Iterable[Mapping[str, Any]]) -> float:
    """Return the capture-stage budget the configured portfolio actually needs.

    The base budget assumes one fetch per source.  A source that declares
    more fetches than that - further ranking pages, an identity route, an
    Amazon Charts landing page, a detail route walked one page per row -
    grows the stage budget by exactly what it declares, at the per-request
    ceiling those fetches are each held to.  A source that declares one page
    adds nothing, which keeps the bound tight for the single-page sources
    that make up most of a portfolio.

    The result is a pure function of configuration.  It reads no clock and
    makes no request, so a run's budget is knowable before the run starts.
    """
    declared_seconds = sum(declared_request_allowance(source, CAPTURE_SOURCE_TIMEOUT_SECONDS) for source in sources)
    return CAPTURE_RUNTIME_BUDGET_SECONDS + declared_seconds

"""A declared run of numbered pages for one exact book list (Issue #1306).

Some exact book lists print their books over several server-rendered pages
of one URL, numbered by a query parameter: Kirkus Best Nonfiction 2026 lists
100 books nine to a page, ``?page=2`` to ``?page=12``, and ``?page=13`` wraps
around to the first page's books. The declaration names that parameter, a
page cap, the delay the site asks for between two requests, and the path
pattern of a book-level link. It is a fixed operator declaration on the
default collector (ADR 0005, ADR 0006): the run never follows a link, it
requests the configured URL and then the same URL with the parameter set to
2, 3, ... in turn.

Page 1 is the configured URL unchanged, so the configured URL never carries
the declared parameter. Every fetched page, the one that ends the run
included, must show the source's configured page identity before its links
are judged: a page that answers 200 with some other page (an error page, a
sign-in wall) fails the source and is never read as the end of the list.
The run ends at the first page that lists no book-level link an earlier
page did not list: a page without book links (the list ended) or a page that
repeats the first page's books (the site wrapped around). That page is not
part of the capture. Every other way a run can end fails the whole source: a
page that repeats an earlier page that is not the first one, a second page
that already lists nothing new (the parameter did not page), the cap reached
while pages still list new books, and any page that cannot be fetched. A run
never keeps pages 1..k and drops the rest, because Kirkus books must never go
missing silently (#873).

The capture keeps page 1 where every single-page capture keeps its page
(``source_page`` and ``html``), pages 2..n in order under ``list_pages``,
each with its own ``page_number``, ``source_page`` and ``html``, and how the
run ended under ``list_page_run_end``: the number of the page that ended it
and whether that page was empty or wrapped around. A capture of a declared
run is read only when its pages run contiguously from page 1 up to the page
before that stop page, so a capture that lost its last pages is refused. A
capture without ``list_pages`` is a single-page capture exactly as before.
Every page, page 1 included, must stay on its own URL, so a configured URL
that resolves to a numbered page or another query fails the run; a replayed
capture is checked page by page the same way, page identity included. When
the source declares ``entry_section_heading``, only the book links inside
that section count, the section grounding reads. When it declares
``entry_scope_selector``, only the book links inside the declared entry rows
count, the rows the probe reads (Issue #1311).

A run may also declare how many books the list publishes
(``list_page_expected_books``, Issue #1316). A run, live or replayed, that
links fewer distinct books than that fails the source with
``list_page_run_short``: a numbered page that answers with the list's heading
but no cards would otherwise end the run early as if the list were over. A
replay fixture keeps only a few samples of its first page, so its end record
lists that page's book links as they were read, URLs only.

Every mention of the run carries the configured URL as ``source_url``; its
evidence link is grounded against the captured page its extraction batch
read. The grounded mentions are then compared with each page's book links: a
fresh extraction that leaves a page without a grounded book fails, and fewer
grounded books than the pages link is reported as incomplete coverage.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urljoin
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from autoscout import elapsed_time
from autoscout import web_door

if TYPE_CHECKING:
    from autoscout.source_page_identity import SourceListEntry

LIST_PAGE_QUERY_PARAM_FIELD = "list_page_query_param"
LIST_PAGE_MAX_PAGES_FIELD = "list_page_max_pages"
LIST_PAGE_REQUEST_DELAY_FIELD = "list_page_request_delay_seconds"
LIST_PAGE_BOOK_LINK_PATTERN_FIELD = "list_page_book_link_pattern"
LIST_PAGE_RUN_FIELDS: tuple[str, ...] = (
    LIST_PAGE_QUERY_PARAM_FIELD,
    LIST_PAGE_MAX_PAGES_FIELD,
    LIST_PAGE_REQUEST_DELAY_FIELD,
    LIST_PAGE_BOOK_LINK_PATTERN_FIELD,
)
# The number of books the list publishes (Issue #1316): optional, and a run
# that links fewer distinct books fails the source, so a page that answers with
# its heading but no cards never cuts the list short silently.
LIST_PAGE_EXPECTED_BOOKS_FIELD = "list_page_expected_books"
# Every field of a run declaration, the required four and the optional count.
LIST_PAGE_RUN_DECLARATION_FIELDS: tuple[str, ...] = (*LIST_PAGE_RUN_FIELDS, LIST_PAGE_EXPECTED_BOOKS_FIELD)
# Pages 2..n of a run, in order, in the capture and in its replay fixture.
LIST_PAGES_CAPTURE_FIELD = "list_pages"
# How the run ended: the page that ended it and its kind, in the capture and its replay fixture.
LIST_PAGE_RUN_END_FIELD = "list_page_run_end"
STOP_EMPTY = "empty"
STOP_WRAP = "wrap"
STOP_KINDS = frozenset({STOP_EMPTY, STOP_WRAP})
# In the run end record of a replay fixture only: the distinct book links page 1
# listed before the fixture minimised it to a few samples, each as the page linked
# it without its fragment, so the declared count is checked against the run that
# was read and a book of page 1 a later page lists again is counted once (Issue
# #1316). Each is judged by the declared pattern on its own path, and compared with
# other links by ``link_key`` only. Later pages keep every entry, so they are
# counted as the fixture holds them.
MINIMISED_FIRST_PAGE_LINKS_FIELD = "minimised_first_page_book_links"
# The captured page an extracted row was read from, on each row of a merged
# extraction of a run; grounding reads that page first.
LIST_PAGE_NUMBER_ENTRY_FIELD = "list_page_number"

# A run reads page 1, page 2 and the page that ends it, so it needs three requests.
LIST_PAGE_MIN_MAX_PAGES = 3
LIST_PAGE_MAX_PAGES_CEILING = 20
LIST_PAGE_MIN_DELAY_SECONDS = 1
LIST_PAGE_MAX_DELAY_SECONDS = 60
# All declared requests and delays of one run may cost no more than the
# longest ranking detail route costs (ADR 0011).
LIST_PAGE_MAX_RUN_ALLOWANCE_SECONDS = 600

_QUERY_PARAM_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")

FAILURE_FIRST_PAGE_EMPTY = "list_page_first_page_empty"
FAILURE_NOT_PAGED = "list_page_not_paged"
FAILURE_REPEATED = "list_page_repeated"
FAILURE_CAP = "list_page_cap"
FAILURE_FETCH = "list_page_fetch"
FAILURE_WRONG_TARGET = "list_page_wrong_target"
FAILURE_CAPTURE = "list_page_capture"
FAILURE_PAGE_IDENTITY = "list_page_identity"
FAILURE_EXTRACTION_EMPTY = "list_page_extraction_empty"
FAILURE_PAGE_WITHOUT_BOOK = "list_page_without_grounded_book"
FAILURE_SHORT = "list_page_run_short"
# The run could not have its host within its bounded handoff or before the capture deadline (Issue #1316).
FAILURE_HOST_BUSY = "list_page_host_busy"
# The Web Door refused a request of the run before sending it (Issue #1389).
FAILURE_WEB_DOOR_REFUSED = "list_page_web_door_refused"


class ListPageRunError(ValueError):
    """A declared page run that cannot be kept; *reason_code* names why."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


def refused_run_error(refusal: web_door.WebDoorRefusal) -> ListPageRunError:
    """The named failure of a run whose request the Web Door refused, with the door's reason code and entry."""
    return ListPageRunError(
        FAILURE_WEB_DOOR_REFUSED, f"the Web Door refused a request of the list page run: {refusal.describe()}"
    )


def default_pause(seconds: float) -> None:
    """Wait between two requests of a run, on the run's clock (#1369); a test replaces it on this module."""
    elapsed_time.sleep(seconds)


def list_page_run_declared(source: Mapping[str, Any]) -> bool:
    """Say whether *source* declares any field of a page run."""
    return any(name in source for name in LIST_PAGE_RUN_DECLARATION_FIELDS)


def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _request_allowance_seconds() -> float:
    from autoscout.runtime_budget import CAPTURE_SOURCE_TIMEOUT_SECONDS

    return float(CAPTURE_SOURCE_TIMEOUT_SECONDS)


def run_allowance_seconds(max_pages: int, delay_seconds: float, request_allowance_seconds: float) -> float:
    """Return what the requests after the first and the delays before them cost.

    One rule, stated once: the capture stage budget, the per-source
    allowance and the declaration check all read it.
    """
    return (max_pages - 1) * (request_allowance_seconds + delay_seconds)


def validate_list_page_run_declaration(source: Mapping[str, Any], *, heading_required: bool = True) -> str:
    """Return why a declared page run cannot be used, or ``""``.

    A source that declares none of the fields passes unchanged. Every page
    of a run is judged by the page heading, so a run needs a nonblank
    ``expected_page_heading`` however the exact-book-list family is
    selected. Only the probe passes *heading_required* false: it validates
    the declaration before its first request, and the heading it detects on
    page 1 is the one onboarding writes.
    """
    if not list_page_run_declared(source):
        return ""
    from autoscout.source_collectors.base import contract_family
    from autoscout.source_metadata import PAGE_CATEGORY_ALLOWLIST_FIELD

    family = contract_family(dict(source))
    if family != "exact-book-list":
        return f"a list page run applies only to an exact-book-list source, not {family}"
    missing = [name for name in LIST_PAGE_RUN_FIELDS if name not in source]
    if missing:
        return "list page run is missing: " + ", ".join(missing)
    if heading_required and not str(source.get("expected_page_heading") or "").strip():
        return "a list page run needs a nonblank expected_page_heading, the identity every page must show"
    query_param = source.get(LIST_PAGE_QUERY_PARAM_FIELD)
    if not isinstance(query_param, str) or not _QUERY_PARAM_RE.fullmatch(query_param.strip()):
        return f"{LIST_PAGE_QUERY_PARAM_FIELD} must be one query parameter name"
    max_pages = _positive_int(source.get(LIST_PAGE_MAX_PAGES_FIELD))
    if max_pages is None or max_pages < LIST_PAGE_MIN_MAX_PAGES:
        return f"{LIST_PAGE_MAX_PAGES_FIELD} must be an integer of at least {LIST_PAGE_MIN_MAX_PAGES}"
    if max_pages > LIST_PAGE_MAX_PAGES_CEILING:
        return f"{LIST_PAGE_MAX_PAGES_FIELD} must not exceed {LIST_PAGE_MAX_PAGES_CEILING}"
    delay = _positive_int(source.get(LIST_PAGE_REQUEST_DELAY_FIELD))
    if delay is None or delay < LIST_PAGE_MIN_DELAY_SECONDS:
        return f"{LIST_PAGE_REQUEST_DELAY_FIELD} must be an integer of at least {LIST_PAGE_MIN_DELAY_SECONDS}"
    if delay > LIST_PAGE_MAX_DELAY_SECONDS:
        return f"{LIST_PAGE_REQUEST_DELAY_FIELD} must not exceed {LIST_PAGE_MAX_DELAY_SECONDS}"
    pattern = source.get(LIST_PAGE_BOOK_LINK_PATTERN_FIELD)
    if not isinstance(pattern, str) or not pattern.strip():
        return f"{LIST_PAGE_BOOK_LINK_PATTERN_FIELD} must be a nonblank regular expression"
    try:
        re.compile(pattern.strip())
    except re.error as exc:
        return f"{LIST_PAGE_BOOK_LINK_PATTERN_FIELD} is malformed: {exc}"
    url = str(source.get("url", "")).strip()
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "a list page run needs an http(s) source url"
    if any(name == query_param.strip() for name, _value in parse_qsl(parsed.query, keep_blank_values=True)):
        return (
            f"the source url of a list page run is page 1 and must not carry the {query_param.strip()!r} "
            "query parameter"
        )
    allowance = run_allowance_seconds(max_pages, delay, _request_allowance_seconds())
    if allowance > LIST_PAGE_MAX_RUN_ALLOWANCE_SECONDS:
        return (
            f"a list page run of {max_pages} pages {delay} seconds apart needs {allowance:g} seconds of capture "
            f"time; the runtime budget allows at most {LIST_PAGE_MAX_RUN_ALLOWANCE_SECONDS}"
        )
    if PAGE_CATEGORY_ALLOWLIST_FIELD in source:
        return f"a list page run cannot be combined with {PAGE_CATEGORY_ALLOWLIST_FIELD}"
    if str(source.get("entry_section_heading") or "").strip() and str(source.get("entry_scope_selector") or "").strip():
        # One way to bound the list's links per source; no source needs both (Issue #1311).
        return "a list page run reads entry_section_heading or entry_scope_selector, not both"
    if LIST_PAGE_EXPECTED_BOOKS_FIELD in source:
        expected = _positive_int(source.get(LIST_PAGE_EXPECTED_BOOKS_FIELD))
        if expected is None or expected < 1:
            return f"{LIST_PAGE_EXPECTED_BOOKS_FIELD} must be a positive integer"
    return ""


def onboarding_source(values: Mapping[str, Any]) -> dict[str, Any]:
    """Return onboarding *values* as the source the scaffold writes from them.

    Onboarding writes a source without a contract family, or with
    ``exact-book-list``, as an exact-book-list source; any other family keeps
    its own contract.
    """
    source = dict(values)
    family = str(source.get("contract_family", "")).strip().casefold()
    if family in {"", "exact-book-list"}:
        source.pop("contract_family", None)
        source["metadata_exact_book_list"] = True
    else:
        source["contract_family"] = family
    return source


def validate_onboarding_list_page_run(values: Mapping[str, Any], *, heading_required: bool = True) -> str:
    """Return why the probe, the scaffold or the add-source preview refuses a page run, or ``""``."""
    if not list_page_run_declared(values):
        return ""
    return validate_list_page_run_declaration(onboarding_source(values), heading_required=heading_required)


class _LinkParser(HTMLParser):
    """Collect the href of every visible anchor, in document order.

    An anchor is visible by the rules exact-list grounding applies to the
    same page (``_push_visibility``): one inside ``script``/``style``/
    ``template``/``noscript``, or inside an element marked ``hidden``,
    ``aria-hidden="true"`` or styled ``display:none``/``visibility:hidden``,
    is never a book of the list.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []
        self._visibility: list[Any] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        from autoscout.source_page_identity import _push_visibility

        tag = tag.casefold()
        if _push_visibility(self._visibility, tag, attrs):
            return
        if tag == "a":
            for name, value in attrs:
                if name.casefold() == "href" and value:
                    self.hrefs.append(value.strip())

    def handle_endtag(self, tag: str) -> None:
        from autoscout.source_page_identity import _pop_visibility

        _pop_visibility(self._visibility, tag.casefold())


def link_key(url: str) -> tuple[str, str, str, str]:
    """Return the one identity of a book-level link across a run (Issue #1306).

    Stop detection, the new-link check of every page, the distinct count and
    coverage all compare links by it: scheme and host without case, the path
    without its trailing slash, and the query, so ``/book/`` and ``/book``
    are one book.
    """
    parts = urlsplit(url.strip())
    return (parts.scheme.casefold(), parts.netloc.casefold(), parts.path.rstrip("/"), parts.query)


def book_level_link(href: str, page_url: str, configured_url: str, pattern: re.Pattern[str]) -> str:
    """Return *href* as a book-level link of the list, or an empty string when it is none.

    A book-level link is an http(s) link on the host of *configured_url*
    whose path matches the declared *pattern*; it is resolved against
    *page_url* and returned without its fragment. The page run and the
    entries of the exact-list probe both judge links by it (Issue #1311).
    """
    parts = urlsplit(urljoin(page_url, href))
    host = (urlsplit(configured_url).hostname or "").casefold()
    if parts.scheme not in {"http", "https"} or (parts.hostname or "").casefold() != host:
        return ""
    if not pattern.search(parts.path):
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def entry_book_link(entry: SourceListEntry, configured_url: str, pattern: re.Pattern[str] | None) -> str:
    """Return the link of a parsed list *entry* when it is a book-level link of the list, or an empty string.

    The one predicate the exact-list probe and a scoped page run both apply
    (Issue #1311): the entry parser's own book link (visible text, an
    http(s) URL, not an action, author or site-chrome link), and, when the
    source declares a book-link *pattern*, a ``book_level_link`` of
    *configured_url* as well. A "Read more" link under the book path is an
    action link, so it is never a new book of the run.
    """
    from autoscout.source_page_identity import LINK_KIND_BOOK

    parts = urlsplit(entry.url)
    if entry.link_kind != LINK_KIND_BOOK or not entry.title.strip():
        return ""
    if parts.scheme.casefold() not in {"http", "https"} or not parts.netloc:
        return ""
    if pattern is None:
        return entry.url
    return book_level_link(entry.url, entry.url, configured_url, pattern)


def declared_book_link_pattern(source: Mapping[str, Any]) -> re.Pattern[str] | None:
    """Return the source's declared ``list_page_book_link_pattern``, or ``None`` when it declares none.

    Exact-list grounding reads it (Issue #1316): an evidence URL the pattern
    does not accept is no book of the list, live or replayed. A malformed
    pattern is ``None`` here; config load refuses it.
    """
    pattern = str(source.get(LIST_PAGE_BOOK_LINK_PATTERN_FIELD) or "").strip()
    if not pattern:
        return None
    try:
        return re.compile(pattern)
    except re.error:
        return None


@dataclass(frozen=True)
class ListPageRun:
    """One validated page-run declaration."""

    url: str
    query_param: str
    max_pages: int
    delay_seconds: int
    book_link_pattern: re.Pattern[str]
    # The declared section grounding reads (``entry_section_heading``); empty for the whole page.
    entry_section_heading: str = ""
    # The declared entry scope the probe reads (``entry_scope_selector``); empty for the whole page.
    entry_scope_selector: str = ""
    # The declared number of books of the list (``list_page_expected_books``); ``None`` when undeclared.
    expected_books: int | None = None

    @classmethod
    def from_source(cls, source: Mapping[str, Any], *, heading_required: bool = True) -> ListPageRun | None:
        """Return the declared run, or ``None`` when the source declares none.

        Raises ``ListPageRunError`` for a declaration that validation refuses,
        so a misconfigured run never collects one page as if it were the list.
        """
        if not list_page_run_declared(source):
            return None
        error = validate_list_page_run_declaration(source, heading_required=heading_required)
        if error:
            raise ListPageRunError("list_page_declaration", error)
        return cls(
            url=str(source["url"]).strip(),
            query_param=str(source[LIST_PAGE_QUERY_PARAM_FIELD]).strip(),
            max_pages=int(source[LIST_PAGE_MAX_PAGES_FIELD]),
            delay_seconds=int(source[LIST_PAGE_REQUEST_DELAY_FIELD]),
            book_link_pattern=re.compile(str(source[LIST_PAGE_BOOK_LINK_PATTERN_FIELD]).strip()),
            entry_section_heading=str(source.get("entry_section_heading") or "").strip(),
            entry_scope_selector=str(source.get("entry_scope_selector") or "").strip(),
            expected_books=(
                int(source[LIST_PAGE_EXPECTED_BOOKS_FIELD]) if LIST_PAGE_EXPECTED_BOOKS_FIELD in source else None
            ),
        )

    def check_listed_books(self, listed: int) -> None:
        """Raise ``list_page_run_short`` when the run listed fewer distinct books than the declared count."""
        if self.expected_books is not None and listed < self.expected_books:
            raise ListPageRunError(
                FAILURE_SHORT,
                f"List page run linked {listed} books, fewer than the declared "
                f"{LIST_PAGE_EXPECTED_BOOKS_FIELD}={self.expected_books}",
            )

    def page_url(self, page_number: int) -> str:
        """Return page *page_number*: the configured URL itself for page 1, the numbered URL after it."""
        if page_number == 1:
            return self.url
        parts = urlsplit(self.url)
        query = [(name, value) for name, value in parse_qsl(parts.query, keep_blank_values=True)]
        query = [(name, value) for name, value in query if name != self.query_param]
        query.append((self.query_param, str(page_number)))
        return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))

    def book_links(self, html: str, page_url: str) -> tuple[str, ...]:
        """Return the page's book-level links in document order, each once by ``link_key``.

        A book-level link is a visible anchor on the configured site whose
        path matches the declared pattern; its fragment is dropped. A run
        whose source declares ``entry_section_heading`` reads only that
        section, the one grounding reads, so a sidebar beside the list is
        never counted; a page without that section exactly once raises
        ``ListPageRunError``. A run whose source declares
        ``entry_scope_selector`` reads only the links inside the declared
        entry rows, the ones the probe counts, so a menu or footer link is
        never a book of the list (Issue #1311).
        """
        if self.entry_section_heading:
            from autoscout.source_page_identity import entry_section_html

            section = entry_section_html(html, self.entry_section_heading)
            if section is None:
                raise ListPageRunError(
                    FAILURE_PAGE_IDENTITY,
                    f"entry section {self.entry_section_heading!r} is not present exactly once on {page_url}",
                )
            html = section
        if self.entry_scope_selector:
            candidates = self._entry_scope_links(html, page_url)
        else:
            parser = _LinkParser()
            parser.feed(html)
            parser.close()
            candidates = [book_level_link(href, page_url, self.url, self.book_link_pattern) for href in parser.hrefs]
        links: list[str] = []
        keys: set[tuple[str, str, str, str]] = set()
        for link in candidates:
            if link and link_key(link) not in keys:
                keys.add(link_key(link))
                links.append(link)
        return tuple(links)

    def _entry_scope_links(self, html: str, page_url: str) -> list[str]:
        """Return the book-level links inside the declared entry rows, judged as the probe judges them.

        A page without a row that shows an entry (no scope, an empty scope,
        or rows without an entry) has no book link, so the list ended there.
        A scope the probe would refuse otherwise (ambiguous, hidden, chrome)
        raises ``ListPageRunError``: the page is not the list the probe read.
        """
        from autoscout.source_page_identity import recent_capture
        from autoscout.source_page_identity import server_rendered_list_entries

        failure = recent_capture(html, page_url).entry_scope(self.entry_scope_selector).failure_cause
        if failure in _ENTRY_SCOPE_WITHOUT_ENTRIES:
            return []
        if failure is not None:
            raise ListPageRunError(
                FAILURE_PAGE_IDENTITY,
                f"entry scope {self.entry_scope_selector!r} on {page_url} is refused: {failure}",
            )
        entries = server_rendered_list_entries(html, page_url, self.entry_scope_selector)
        return [entry_book_link(entry, self.url, self.book_link_pattern) for entry in entries]


# Entry scope failures that mean a page shows no entry, the way an empty last page of a list does.
_ENTRY_SCOPE_WITHOUT_ENTRIES = frozenset(
    {"entry_scope_missing", "entry_scope_empty", "entry_scope_no_candidate_entries"}
)


@dataclass(frozen=True)
class CapturedListPage:
    """One page of a run as it was captured."""

    page_number: int
    source_page: str
    html: str
    resolved_url: str = ""

    def to_mapping(self) -> dict[str, Any]:
        result: dict[str, Any] = {"page_number": self.page_number, "source_page": self.source_page}
        if self.resolved_url:
            result["resolved_url"] = self.resolved_url
        result["html"] = self.html
        return result


@dataclass(frozen=True)
class ListPageRunEnd:
    """How a run ended: the page that ended it, and whether it was empty or wrapped around."""

    stop_page: int
    stop_kind: str

    def to_mapping(self) -> dict[str, Any]:
        return {"stop_page": self.stop_page, "stop_kind": self.stop_kind}


@dataclass
class ListPageRunState:
    """The pure stop rule of one run: feed it each fetched page in order."""

    run: ListPageRun
    pages: list[CapturedListPage] = field(default_factory=list)
    # The ``link_key`` of every book link the kept pages listed.
    seen: set[tuple[str, str, str, str]] = field(default_factory=set)
    first_page_links: frozenset[tuple[str, str, str, str]] = frozenset()
    end: ListPageRunEnd | None = None

    @property
    def complete(self) -> bool:
        return self.end is not None

    @property
    def next_page_number(self) -> int:
        return len(self.pages) + 1

    def add(self, html: str, *, resolved_url: str = "") -> None:
        """Judge the next page; mark the run complete at its stop page, or raise ``ListPageRunError``."""
        if self.complete:
            raise ValueError("a complete run takes no further page")
        number = self.next_page_number
        url = self.run.page_url(number)
        links = self.run.book_links(html, url)
        if number == 1:
            if not links:
                raise ListPageRunError(
                    FAILURE_FIRST_PAGE_EMPTY,
                    "List page 1 holds no book-level link matching the declared pattern",
                )
            self.first_page_links = frozenset(link_key(link) for link in links)
        keys = frozenset(link_key(link) for link in links)
        new = keys - self.seen
        if number > 1 and not new:
            if keys and keys != self.first_page_links:
                raise ListPageRunError(FAILURE_REPEATED, f"List page {number} repeated an earlier page out of order")
            if number == 2:
                raise ListPageRunError(
                    FAILURE_NOT_PAGED,
                    f"List page 2 lists no new book: the declared {self.run.query_param!r} parameter did not page",
                )
            # The run is checked once it ended: an empty page that ends it early is no complete list.
            self.run.check_listed_books(len(self.seen))
            self.end = ListPageRunEnd(number, STOP_WRAP if links else STOP_EMPTY)
            return
        if number >= self.run.max_pages:
            raise ListPageRunError(
                FAILURE_CAP,
                f"List page run reached {LIST_PAGE_MAX_PAGES_FIELD}={self.run.max_pages} "
                "while its pages still listed new books",
            )
        self.seen.update(new)
        self.pages.append(CapturedListPage(number, url, html, resolved_url))


def collect_list_page_run(
    run: ListPageRun,
    fetch_page: Callable[[int, str], tuple[str, str]],
    *,
    check_page: Callable[[int, str, str], None] | None = None,
    wait: Callable[[float], None] | None = None,
    before_wait: Callable[[float], None] | None = None,
    owner: object | None = None,
) -> tuple[list[CapturedListPage], ListPageRunEnd]:
    """Fetch the run page by page, waiting the declared delay between two requests.

    *fetch_page* takes the page number and its URL and returns its HTML and
    the URL it resolved to; it raises for a page that cannot be read.
    *check_page* takes the page number, its URL and its HTML and raises for
    a page that does not show the source's page identity; it runs on every
    fetched page, the one that ends the run included, before the page's
    links are judged. *before_wait*, when given, is told the delay before
    each wait, so a caller bounded by a deadline can refuse a wait it cannot
    afford. The run holds its host for all its requests (``web_door.lease``):
    it starts once another collector's request to the host has finished and
    the larger declared delay has passed, and no other collector's request
    reaches the host until the run has ended. A caller that took the host
    itself first (``web_door.lease``), such as capture with its bounded
    handoff or the probe before its HEAD, passes its lease's *owner*, and
    the run keeps that lease without a further wait. Each page is admitted
    by the door (``web_door.admit``), and *fetch_page* opens it with the
    admission ``web_door.admitted`` finds: exactly one request, following no
    redirect, so a redirect answer is a wrong target. Returns the captured
    pages, the first one included, and how the run ended; raises
    ``ListPageRunError`` when the run cannot be kept, ``list_page_web_door_refused``
    when the door refuses one of its requests.
    """
    state = ListPageRunState(run)
    # Looked up at call time, so a test that replaces ``default_pause`` is honoured.
    sleeper = wait if wait is not None else (lambda seconds: default_pause(seconds))

    def pause(seconds: float) -> None:
        if before_wait is not None:
            before_wait(seconds)
        sleeper(seconds)

    # The run holds the host from its first request to its last, so another collector's
    # requests to it, such as the Kirkus pass beside capture, wait until the run has ended
    # and then the larger declared delay; the run keeps only its own pause (Issue #1316).
    owner = object() if owner is None else owner
    try:
        with web_door.lease(run.url, run.delay_seconds, owner=owner, wait=pause):
            while state.end is None:
                _collect_next_page(run, state, fetch_page, check_page, pause, owner)
    except web_door.WebDoorRefusal as refusal:
        raise refused_run_error(refusal) from None
    return state.pages, state.end


def _collect_next_page(
    run: ListPageRun,
    state: ListPageRunState,
    fetch_page: Callable[[int, str], tuple[str, str]],
    check_page: Callable[[int, str, str], None] | None,
    pause: Callable[[float], None],
    owner: object,
) -> None:
    """Fetch, check and add the run's next page, the declared delay after the one before."""
    number = state.next_page_number
    url = run.page_url(number)
    if number > 1:
        # A delay the run cannot afford stops the page before it is admitted; a replay gives the night's (#1422).
        web_door.paused(url, pause, run.delay_seconds)
    with web_door.admit(url, run.delay_seconds, owner=owner, wait=pause):
        html, resolved_url = fetch_page(number, url)
    # Page 1 included: the configured URL must not resolve to a numbered page or another query.
    if not same_page_target(url, resolved_url):
        raise ListPageRunError(FAILURE_WRONG_TARGET, f"List page {number} resolved to a different target")
    if check_page is not None:
        check_page(number, url, html)
    state.add(html, resolved_url=resolved_url)


def same_page_target(requested: str, resolved: str) -> bool:
    """Say whether a response stayed on the requested numbered page."""
    if not resolved:
        return True
    want = urlsplit(requested)
    got = urlsplit(resolved)
    return (
        want.scheme.casefold() == got.scheme.casefold()
        and want.netloc.casefold() == got.netloc.casefold()
        and want.path.rstrip("/") == got.path.rstrip("/")
        and sorted(parse_qsl(want.query, keep_blank_values=True))
        == sorted(parse_qsl(got.query, keep_blank_values=True))
    )


def page_data_with_run(
    page_data: Mapping[str, Any], pages: Sequence[CapturedListPage], end: ListPageRunEnd
) -> dict[str, Any]:
    """Return *page_data* (page 1) with pages 2..n of the run under ``list_pages`` and how it ended."""
    result = dict(page_data)
    result[LIST_PAGES_CAPTURE_FIELD] = [page.to_mapping() for page in pages[1:]]
    result[LIST_PAGE_RUN_END_FIELD] = end.to_mapping()
    return result


def retained_run_fields(page_data: Mapping[str, Any], source: Mapping[str, Any], max_bytes: int) -> dict[str, Any]:
    """Return the run fields every capture writer keeps beside page 1, or ``{}`` without a run.

    The one serialization of a run in a capture: pages 2..n under
    ``list_pages``, each sanitized and bounded as a page capture is, and how
    the run ended. The run is checked against its declaration first, so no
    writer keeps a cut or reordered run.
    """
    from autoscout.ranking_evidence import RankingPageEvidence

    pages = captured_pages(page_data, source)
    if len(pages) == 1:
        return {}
    retained: list[dict[str, Any]] = []
    for number, page in enumerate(pages[1:], start=2):
        evidence = RankingPageEvidence(rows_html=str(page["html"])).sanitized(
            rows_max_bytes=max_bytes, identity_max_bytes=max_bytes
        )
        entry: dict[str, Any] = {"page_number": number, "source_page": page["source_page"]}
        if page.get("resolved_url"):
            entry["resolved_url"] = page["resolved_url"]
        entry["html"] = evidence.rows_html
        retained.append(entry)
    return {LIST_PAGES_CAPTURE_FIELD: retained, LIST_PAGE_RUN_END_FIELD: dict(page_data[LIST_PAGE_RUN_END_FIELD])}


def list_page_entries(entries: Sequence[Any], page_number: int) -> list[Any]:
    """Return the extracted *entries* of page *page_number*, each row marked with its page."""
    return [
        {**entry, LIST_PAGE_NUMBER_ENTRY_FIELD: page_number} if isinstance(entry, Mapping) else entry
        for entry in entries
    ]


def captured_pages(page_data: Mapping[str, Any], source: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return every page of a capture as its own page mapping, page 1 first.

    A source without a run declaration and a capture without ``list_pages``
    give the one page as it is. A capture of a declared run must hold the
    run exactly: page 1 at the configured URL and pages 2..n numbered in
    order at their own URLs, at least two pages, at most the cap, and a
    record of how the run ended whose stop page directly follows the last
    retained page. Every page, page 1 included, is checked as the live run
    checks it before it is used as evidence: a resolved URL must stay on the
    page's own target, and the page must show the source's page identity
    (the same page-shape check, ``expected_page_heading`` included). Raises
    ``ListPageRunError`` otherwise, so a replay never reads a cut run, or
    another list's page filed under a page URL, as the whole list.
    """
    declared = list_page_run_declared(source)
    further = page_data.get(LIST_PAGES_CAPTURE_FIELD)
    if not declared:
        if further is not None or LIST_PAGE_RUN_END_FIELD in page_data:
            raise ListPageRunError(FAILURE_CAPTURE, "the capture holds list pages but the source declares no page run")
        return [dict(page_data)]
    run = ListPageRun.from_source(source)
    assert run is not None
    if not isinstance(further, list) or not further:
        raise ListPageRunError(FAILURE_CAPTURE, "the capture of a declared list page run holds only its first page")
    if len(further) + 1 >= run.max_pages:
        raise ListPageRunError(FAILURE_CAPTURE, "the capture holds more list pages than the declared run allows")
    end = page_data.get(LIST_PAGE_RUN_END_FIELD)
    if (
        not isinstance(end, Mapping)
        or _positive_int(end.get("stop_page")) is None
        or end.get("stop_kind") not in STOP_KINDS
    ):
        raise ListPageRunError(FAILURE_CAPTURE, "the capture of a declared list page run does not record how it ended")
    if end["stop_page"] != len(further) + 2:
        raise ListPageRunError(
            FAILURE_CAPTURE,
            f"the capture holds list pages 1 to {len(further) + 1}, but the run ended at page {end['stop_page']}",
        )
    base = {
        key: value for key, value in page_data.items() if key not in {LIST_PAGES_CAPTURE_FIELD, LIST_PAGE_RUN_END_FIELD}
    }
    if str(base.get("source_page", "")).strip() != run.url:
        raise ListPageRunError(FAILURE_CAPTURE, "captured list page 1 is not the configured source URL")
    pages = [base]
    for index, page in enumerate(further, start=2):
        if not isinstance(page, Mapping):
            raise ListPageRunError(FAILURE_CAPTURE, f"captured list page {index} is not an object")
        if page.get("page_number") != index or str(page.get("source_page", "")) != run.page_url(index):
            raise ListPageRunError(
                FAILURE_CAPTURE, f"captured list page {index} is not page {index} of the declared run"
            )
        html = page.get("html")
        if not isinstance(html, str) or not html:
            raise ListPageRunError(FAILURE_CAPTURE, f"captured list page {index} holds no HTML")
        entry = {**base, "source_page": page["source_page"], "html": html}
        if page.get("resolved_url"):
            entry["resolved_url"] = page["resolved_url"]
        else:
            entry.pop("resolved_url", None)
        pages.append(entry)
    for number, page in enumerate(pages, start=1):
        _check_captured_page(number, page, source)
    first_page_links = _minimised_first_page_links(end, run, pages[0])
    # As the live run keeps a page only when it lists a book no earlier page listed,
    # page 1's books before the fixture minimised it included.
    new_links = _new_links_by_page(run, pages, first_page_links=first_page_links)
    for number, new in enumerate(new_links, start=1):
        if not new:
            raise ListPageRunError(
                FAILURE_CAPTURE, f"captured list page {number} lists no book link an earlier page did not list"
            )
    first_page_count = len(first_page_links) if first_page_links else len(new_links[0])
    run.check_listed_books(first_page_count + sum(len(new) for new in new_links[1:]))
    return pages


def _minimised_first_page_links(end: Mapping[str, Any], run: ListPageRun, first_page: Mapping[str, Any]) -> list[str]:
    """Return the book links page 1 listed before a replay fixture minimised it, or ``[]`` for a capture.

    A capture holds every page as it was read. A replay fixture keeps a few
    samples of page 1, so its end record lists page 1's distinct book links
    as they were read; each must be a book link of the run as it is recorded,
    its own path judged by the declared pattern, so a pattern that asks for
    the trailing slash the site links with accepts it. Each is listed once
    and every link page 1 still links must be among them, both compared by
    ``link_key``.
    """
    if MINIMISED_FIRST_PAGE_LINKS_FIELD not in end:
        return []
    recorded = end.get(MINIMISED_FIRST_PAGE_LINKS_FIELD)
    invalid = ListPageRunError(
        FAILURE_CAPTURE,
        f"the capture's {MINIMISED_FIRST_PAGE_LINKS_FIELD} must list page 1's distinct book links, "
        "every link its page 1 still links among them",
    )
    if not isinstance(recorded, list) or not recorded:
        raise invalid
    keys: set[tuple[str, str, str, str]] = set()
    for link in recorded:
        if not isinstance(link, str) or book_level_link(link, run.url, run.url, run.book_link_pattern) != link:
            raise invalid
        keys.add(link_key(link))
    held = run.book_links(str(first_page.get("html", "")), str(first_page.get("source_page", "")))
    if len(keys) != len(recorded) or any(link_key(link) not in keys for link in held):
        raise invalid
    return list(recorded)


def first_page_book_links(page_data: Mapping[str, Any], source: Mapping[str, Any]) -> list[str]:
    """Return the distinct book-level links page 1 of the source's declared run lists, as a fixture records them.

    Each is the link as the page linked it, resolved and without its
    fragment (``book_level_link``), never its ``link_key``: the declared
    pattern judges the recorded link's own path.
    """
    run = ListPageRun.from_source(source)
    assert run is not None
    return list(run.book_links(str(page_data.get("html", "")), str(page_data.get("source_page", ""))))


def _new_links_by_page(
    run: ListPageRun, pages: Sequence[Mapping[str, Any]], *, first_page_links: Sequence[str] = ()
) -> list[list[str]]:
    """Return, per page in order, its book links that no earlier page listed, by ``link_key``.

    *first_page_links* are the books page 1 listed before a replay fixture
    minimised it; a later page's link among them is no new book.
    """
    seen: set[tuple[str, str, str, str]] = set()
    result: list[list[str]] = []
    for page in pages:
        links = run.book_links(str(page.get("html", "")), str(page.get("source_page", "")))
        new = [link for link in links if link_key(link) not in seen]
        seen.update(link_key(link) for link in new)
        if not result:
            seen.update(link_key(link) for link in first_page_links)
        result.append(new)
    return result


def _check_captured_page(number: int, page: Mapping[str, Any], source: Mapping[str, Any]) -> None:
    """Refuse a captured page that left its own target or does not show the source's page identity."""
    from autoscout.source_page_identity import validate_page_shape

    if not same_page_target(str(page["source_page"]), str(page.get("resolved_url") or "")):
        raise ListPageRunError(FAILURE_WRONG_TARGET, f"captured list page {number} resolved to a different target")
    shape_error = validate_page_shape(dict(source), dict(page))
    if shape_error:
        raise ListPageRunError(FAILURE_PAGE_IDENTITY, f"captured list page {number}: {shape_error}")


def configured_source_url(source_url: str, pages: Sequence[Mapping[str, Any]]) -> str | None:
    """Return the configured URL a mention of a run must carry, or ``None`` for a URL no page of the run has.

    *pages* are the run's captured pages, page 1 (the configured URL) first.
    A mention that names one of the run's numbered page URLs is a mention of
    the configured source; the comparison keeps the query, so a URL that
    differs only by its query is not the configured URL. A blank URL is
    returned unchanged for the exact-list validator to refuse.
    """
    configured = str(pages[0]["source_page"])
    if not source_url.strip():
        return source_url
    if any(same_page_target(str(page["source_page"]), source_url.strip()) for page in pages):
        return configured
    return None


@dataclass(frozen=True)
class ListPageRunCoverage:
    """How many of a run's book links the grounded mentions name, and the pages that yielded none."""

    listed: int
    covered: int
    pages_without_book: tuple[int, ...]

    @property
    def missing(self) -> int:
        return self.listed - self.covered

    def shortfall_marker(self) -> dict[str, Any]:
        """The incomplete-coverage record of a run that kept fewer books than its pages link, or none.

        The record every partial source writes (Issue #668): the weekly
        completion names the source and its missing books among the source
        problems, and the review shows the shortfall, so a run never loses
        books silently (#873).
        """
        if not self.missing:
            return {}
        # A run lists at least two pages, each with a book of its own, so the total is plural.
        return {
            "incomplete_ranking": True,
            "incomplete_ranking_warning": (
                f"incomplete collection: {self.missing} of the {self.listed} books the list pages link "
                "yielded no grounded mention"
            ),
            "raw_row_count": self.covered,
            "expected_raw_row_count": self.listed,
        }

    def page_failure(self) -> str:
        """Why the extraction fails for a retained page that yielded no grounded book, or ``""``."""
        if not self.pages_without_book:
            return ""
        numbers = ", ".join(str(number) for number in self.pages_without_book)
        return f"List page {numbers} of the declared run yielded no grounded book"


def run_coverage(
    page_data: Mapping[str, Any], source: Mapping[str, Any], evidence_urls: Sequence[str]
) -> ListPageRunCoverage | None:
    """Compare the grounded mentions' *evidence_urls* with the book links of every page of the run.

    Returns ``None`` for a source without a run. A page counts its book
    links that no earlier page listed, inside the declared entry section,
    so a page whose only grounded row repeats an earlier page's book (a
    merge keeps the first) yields no book. Raises ``ListPageRunError`` for
    a capture that does not hold the declared run.
    """
    if not list_page_run_declared(source):
        return None
    run = ListPageRun.from_source(source)
    assert run is not None
    pages = captured_pages(page_data, source)
    named = {link_key(url) for url in evidence_urls if url}
    listed = 0
    covered = 0
    without: list[int] = []
    for number, new in enumerate(_new_links_by_page(run, pages), start=1):
        listed += len(new)
        hits = sum(link_key(link) in named for link in new)
        covered += hits
        if not hits:
            without.append(number)
    return ListPageRunCoverage(listed, covered, tuple(without))


def run_book_link_count(page_data: Mapping[str, Any], source: Mapping[str, Any]) -> int | None:
    """Return how many distinct book-level links the captured run lists, or ``None`` without a run."""
    if not list_page_run_declared(source):
        return None
    try:
        run = ListPageRun.from_source(source)
        pages = captured_pages(page_data, source)
    except ListPageRunError:
        return None
    assert run is not None
    return sum(len(new) for new in _new_links_by_page(run, pages))


__all__ = [
    "FAILURE_CAP",
    "FAILURE_CAPTURE",
    "FAILURE_EXTRACTION_EMPTY",
    "FAILURE_FETCH",
    "FAILURE_FIRST_PAGE_EMPTY",
    "FAILURE_HOST_BUSY",
    "FAILURE_NOT_PAGED",
    "FAILURE_PAGE_IDENTITY",
    "FAILURE_PAGE_WITHOUT_BOOK",
    "FAILURE_REPEATED",
    "FAILURE_SHORT",
    "FAILURE_WEB_DOOR_REFUSED",
    "FAILURE_WRONG_TARGET",
    "LIST_PAGES_CAPTURE_FIELD",
    "LIST_PAGE_BOOK_LINK_PATTERN_FIELD",
    "LIST_PAGE_EXPECTED_BOOKS_FIELD",
    "LIST_PAGE_MAX_DELAY_SECONDS",
    "LIST_PAGE_MAX_PAGES_CEILING",
    "LIST_PAGE_MAX_PAGES_FIELD",
    "LIST_PAGE_MAX_RUN_ALLOWANCE_SECONDS",
    "LIST_PAGE_MIN_DELAY_SECONDS",
    "LIST_PAGE_MIN_MAX_PAGES",
    "LIST_PAGE_NUMBER_ENTRY_FIELD",
    "LIST_PAGE_QUERY_PARAM_FIELD",
    "LIST_PAGE_REQUEST_DELAY_FIELD",
    "LIST_PAGE_RUN_DECLARATION_FIELDS",
    "LIST_PAGE_RUN_END_FIELD",
    "LIST_PAGE_RUN_FIELDS",
    "MINIMISED_FIRST_PAGE_LINKS_FIELD",
    "STOP_EMPTY",
    "STOP_KINDS",
    "STOP_WRAP",
    "CapturedListPage",
    "ListPageRun",
    "ListPageRunCoverage",
    "ListPageRunEnd",
    "ListPageRunError",
    "ListPageRunState",
    "captured_pages",
    "collect_list_page_run",
    "configured_source_url",
    "declared_book_link_pattern",
    "default_pause",
    "entry_book_link",
    "first_page_book_links",
    "link_key",
    "list_page_entries",
    "list_page_run_declared",
    "onboarding_source",
    "page_data_with_run",
    "refused_run_error",
    "retained_run_fields",
    "run_allowance_seconds",
    "run_book_link_count",
    "run_coverage",
    "same_page_target",
    "validate_list_page_run_declaration",
    "validate_onboarding_list_page_run",
]

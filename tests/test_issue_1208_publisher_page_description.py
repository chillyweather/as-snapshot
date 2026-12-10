"""A publisher product page that keeps its blurb in ``id="description"`` (issue #1208).

Beacon Press prints the book description as bare text inside
``<div id="description"><span>…<br><br>…``: no paragraph, no main or article
element, no JSON-LD and no meta description. The grounded description stage
fetched the row's own evidence page (issue #760) and rejected it with
``insufficient_subject_text``, so both Beacon books kept the placeholder.

A bare ``id="description"`` is too generic to trust on any page, so it is read
only on the row's own evidence page, which the collected row already names as
this book's page, and only when the ordinary reading of that page finds no
subject text at all. Every page the ordinary reading can read keeps exactly
the source origin/main reads from it.

The stored rows carry ``isbn_discovery_only``: the ISBN the page prints proves
nothing, so the page must name its book itself. Its ``<title>`` reads
``Beacon Press: <title>``; the page's own heading, which that title names, is
offered to the title gate beside it, and its ``Author:`` byline names the
author where nothing else does.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from autoscout.content_description import DESCRIPTION_FALLBACK
from autoscout.content_description import DESCRIPTION_NOT_YET_PUBLISHED_STATUS
from autoscout.grounded_description import BoundedHTTPError
from autoscout.grounded_description import BoundedHTTPFetcher
from autoscout.grounded_description import DiscoveryResult
from autoscout.grounded_description import FetchedSource
from autoscout.grounded_description import GroundedDescriptionStage
from autoscout.grounded_description import HTTPResponse
from autoscout.grounded_description import SynthesisResult
from autoscout.grounded_description import _PageEvidenceParser
from autoscout.grounded_description import committed_source_classifier
from autoscout.review_rendering import assemble_cumulative_review

FIXTURES = Path(__file__).parent / "fixtures" / "issue-1208-beacon-product-pages"
SIGNAL_URL = "https://www.beacon.org/Forthcoming-C1461.aspx"

BOOKS: dict[str, dict[str, Any]] = {
    "bombshell": {
        "url": "https://www.beacon.org/Bombshell-P2620.aspx",
        "file": "bombshell.html",
        "title": "Bombshell",
        "authors": ["Saskia Alaïs"],
        "isbn": "9780807019177",
        "opening": "A bold investigation into how the beauty myth became the West",
    },
    "beach-reading": {
        "url": "https://www.beacon.org/Beach-Reading-P2632.aspx",
        "file": "beach-reading.html",
        "title": "Beach Reading",
        "authors": ["Sari Edelstein"],
        "isbn": "9780807024225",
        "opening": "",
    },
}
URL_FILES = {book["url"]: book["file"] for book in BOOKS.values()}
OTHER = {"bombshell": "beach-reading", "beach-reading": "bombshell"}

DESCRIPTION = (
    "Книга исследует, как представления о красоте управляют жизнью людей: от работы и денег до личных "
    "отношений. Автор показывает, какие экономические и культурные силы стоят за этими стандартами и "
    "почему они кажутся естественными, хотя созданы рынком и медиа."
)


class FixtureTransport:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.urls: list[str] = []

    def request(self, url: str, **_: Any) -> HTTPResponse:
        self.urls.append(url)
        return HTTPResponse(
            url, 200, {"content-type": "text/html; charset=utf-8"}, (FIXTURES / self.files[url]).read_bytes()
        )


class NoDiscovery:
    def __init__(self) -> None:
        self.classifier = committed_source_classifier()

    def discover(self, _: Any, **__: Any) -> list[DiscoveryResult]:
        return []


class Synthesizer:
    def synthesize(self, *_: Any, **__: Any) -> SynthesisResult:
        return SynthesisResult(DESCRIPTION)


def _candidate(
    key: str, *, evidence_url: str | None = None, isbn: str | None = None, authors: list[str] | None = None
) -> dict[str, Any]:
    """The stored row's shape: the ISBN is discovery-only and the publisher is empty."""
    book = BOOKS[key]
    url = evidence_url or book["url"]
    evidence = {
        "evidence_url": url,
        "source_url": SIGNAL_URL,
        "source_name": "Beacon Press — Forthcoming",
        "source_family": "media/curated list",
        "signal_family": "media/curated list",
        "language": "en",
        "market": "USA",
    }
    return {
        "candidate_id": f"{key}|issue-1208",
        "identity_key": f"{book['title'].casefold()}|{book['authors'][0].casefold()}",
        "title": book["title"],
        "english_title": book["title"],
        "primary_authors": list(authors or book["authors"]),
        "isbn": book["isbn"] if isbn is None else isbn,
        "isbn_discovery_only": True,
        "isbn_provenance": {"date": "2026-11-15", "method": "source-page", "url": SIGNAL_URL},
        "publisher": "",
        "candidate_category": "adult nonfiction",
        "update_delta": "new",
        "primary_signal": dict(evidence),
        "source_evidence": [evidence],
    }


def _run(candidate: dict[str, Any], files: dict[str, str]) -> tuple[Any, FixtureTransport]:
    transport = FixtureTransport(files)
    stage = GroundedDescriptionStage(
        NoDiscovery(),
        BoundedHTTPFetcher(transport=transport, min_host_interval_seconds=0),
        Synthesizer(),
        max_workers=1,
    )
    artifact = stage.run(
        [candidate], operation_id="issue-1208", operation_date="2026-11-26", force_candidates=True, history=[]
    )
    return artifact.outcomes[0], transport


def _fetched(url: str, *, origin: str, files: dict[str, str] | None = None) -> FetchedSource:
    classification = committed_source_classifier().classify(url)
    result = DiscoveryResult.from_mapping({**classification, "url": url, "origin": origin, "source_language": "en"})
    fetcher = BoundedHTTPFetcher(transport=FixtureTransport(files or URL_FILES), min_host_interval_seconds=0)
    return fetcher.fetch(result, checked_date="2026-11-26")


def _page_text(key: str) -> str:
    return (FIXTURES / BOOKS[key]["file"]).read_text(encoding="utf-8")


@pytest.mark.parametrize("key", sorted(BOOKS))
def test_beacon_evidence_page_yields_its_description_as_subject(key: str) -> None:
    source = _fetched(BOOKS[key]["url"], origin="row_evidence")

    assert len(source.subject_text) > 200
    if BOOKS[key]["opening"]:
        assert source.subject_text.startswith(BOOKS[key]["opening"])
    # The tab strip and the reading-site links around the blurb are not the description.
    assert "Praise and Reviews" not in source.subject_text
    assert "Goodreads" not in source.subject_text
    # The page title stays as every other page reads it; the page's own heading,
    # which that title names, is offered to the title gate beside it, and the
    # author comes from the "Author:" byline under the heading.
    assert source.title == f"Beacon Press: {BOOKS[key]['title']}"
    assert source.heading_title == BOOKS[key]["title"]
    assert source.primary_authors == tuple(BOOKS[key]["authors"])
    assert source.states_book_author


@pytest.mark.parametrize("isbn", [None, ""], ids=["stored-isbn", "no-isbn"])
@pytest.mark.parametrize("key", sorted(BOOKS))
def test_beacon_evidence_page_grounds_its_own_book_as_single_source(key: str, isbn: str | None) -> None:
    outcome, transport = _run(_candidate(key, isbn=isbn), URL_FILES)

    assert transport.urls == [BOOKS[key]["url"]]
    assert outcome.outcome == "single_source", outcome.reason_code
    assert [(source.canonical_url, source.origin) for source in outcome.research_sources] == [
        (BOOKS[key]["url"], "row_evidence")
    ]


@pytest.mark.parametrize("key", sorted(BOOKS))
def test_beacon_page_of_one_book_never_grounds_the_other(key: str) -> None:
    other_url = BOOKS[OTHER[key]]["url"]
    outcome, transport = _run(_candidate(key, evidence_url=other_url), URL_FILES)

    assert transport.urls == [other_url]
    assert (outcome.outcome, outcome.reason_code) == ("attempted_no_description", "title_mismatch")
    assert not outcome.research_sources


CHROME_PAGE = """<html><head><title>Bombshell | Example Books</title></head><body>
<div id="description">Example Books is an online bookshop with free shipping on every order over thirty
dollars, gift cards, a weekly newsletter, store events, staff picks and a loyalty programme for members
who buy often and want early access to signed editions and special offers from independent publishers.</div>
</body></html>"""


def test_id_description_outside_the_row_evidence_page_is_not_subject_text() -> None:
    for origin, expected in (("discovery", []), ("row_evidence", ["Example Books is an online bookshop"])):
        parser = _PageEvidenceParser(row_evidence_page=origin == "row_evidence")
        parser.feed(CHROME_PAGE)
        parser.finish()
        assert [part[:35] for part in parser.detail_subject_parts] == expected


ASPNET_PAGE = """<html><head><title>Bombshell</title></head><body><form id="aspnetForm" method="post">
<main><p>Saskia Alaïs wrote this book about beauty, power and money in the modern West.</p></main>
</form></body></html>"""


def test_the_aspnet_page_form_is_opened_only_on_the_row_evidence_page() -> None:
    for row_evidence_page, expected in ((False, []), (True, ["Saskia Alaïs wrote this book"])):
        parser = _PageEvidenceParser(row_evidence_page=row_evidence_page)
        parser.feed(ASPNET_PAGE)
        parser.finish()
        assert [part[:28] for part in parser.paragraph_parts] == expected


def test_beacon_page_found_by_discovery_keeps_its_page_form_closed() -> None:
    """End to end: off the row evidence page the whole ASP.NET form stays skipped.

    The ``id="description"`` gate itself is proven on a page without a form
    by ``test_id_description_outside_the_row_evidence_page_is_not_subject_text``.
    """
    url = BOOKS["bombshell"]["url"]
    source = _fetched(url, origin="discovery")

    assert source.subject_text == ""
    assert source.title == "Beacon Press: Bombshell"
    assert source.primary_authors == ()


def test_parked_not_yet_published_card_says_why_it_has_no_description() -> None:
    """The Beacon books' stored state: placeholder, not-yet-published verdict, park date."""
    record = {
        **_candidate("bombshell"),
        "content_description": DESCRIPTION_FALLBACK,
        "content_description_rejection_reason": "work_not_yet_published",
        "description_not_yet_published_date": "2026-11-15",
    }

    rows, _summary = assemble_cumulative_review([], [record], [])

    assert rows[0]["content_description"] == DESCRIPTION_FALLBACK
    assert rows[0]["description_status"] == DESCRIPTION_NOT_YET_PUBLISHED_STATUS


def test_beacon_page_rejects_a_row_with_another_author() -> None:
    outcome, _ = _run(_candidate("bombshell", authors=["Jane Roe"]), URL_FILES)

    assert (outcome.outcome, outcome.reason_code) == ("attempted_no_description", "author_mismatch")
    assert not outcome.research_sources


PAGE_URL = "https://www.beacon.org/Bombshell-P2620.aspx"
BYLINE = '<span class="authorbold">Author: </span><span class="author"><a href="cw_contributorinfo.aspx?ContribID=1">{}</a></span>'
BLURB = (
    "In this explosive investigation the writer exposes the hidden machinery of the beauty economy and shows how "
    "pretty privilege has hardened into a caste system policed by men, women, algorithms and institutions alike."
)


def _aspnet_page(title: str, body: str) -> str:
    return f'<html><head><title>{title}</title></head><body><form id="aspnetForm">{body}</form></body></html>'


def _fetch_inline(tmp_path: Path, html: str, *, url: str = PAGE_URL, origin: str = "row_evidence") -> FetchedSource:
    page = tmp_path / "page.html"
    page.write_text(html, encoding="utf-8")
    # An absolute path replaces the fixture directory in FixtureTransport's join.
    return _fetched(url, origin=origin, files={url: str(page)})


def _praise_and_blurb_page(*, byline: str) -> str:
    """Jane Roe is named with an "Author:" label only inside the blurb and the Praise tab."""
    return _aspnet_page(
        "Beacon Press: Bombshell",
        f"<h1>Bombshell</h1>{byline}"
        f'<div id="description"><span>{BLURB} <span>Author: </span><a href="cw_contributorinfo.aspx?ContribID=2">'
        "Jane Roe</a></span></div>"
        '<div id="quotes"><span>Author: </span><a href="cw_contributorinfo.aspx?ContribID=2">Jane Roe</a></div>',
    )


def test_an_author_label_inside_the_blurb_or_the_praise_tab_is_not_the_book_author(tmp_path: Path) -> None:
    without_byline = _fetch_inline(tmp_path, _praise_and_blurb_page(byline=""))
    with_byline = _fetch_inline(tmp_path, _praise_and_blurb_page(byline=BYLINE.format("Saskia Alaïs")))

    assert without_byline.primary_authors == ()
    assert not without_byline.states_book_author
    assert with_byline.primary_authors == ("Saskia Alaïs",)


def test_a_row_named_only_in_the_blurb_and_praise_is_not_grounded_by_the_byline_page(tmp_path: Path) -> None:
    page = tmp_path / "page.html"
    page.write_text(_praise_and_blurb_page(byline=BYLINE.format("Saskia Alaïs")), encoding="utf-8")

    outcome, _ = _run(_candidate("bombshell", authors=["Jane Roe"]), {PAGE_URL: str(page)})

    assert (outcome.outcome, outcome.reason_code) == ("attempted_no_description", "author_mismatch")


@pytest.mark.parametrize(
    ("page_title", "heading", "url", "expected"),
    [
        # The heading is a segment the page's own <title> names: it is offered.
        ("Beacon Press: Bombshell", "Bombshell", PAGE_URL, "Bombshell"),
        # The <title> does not name the heading, so the heading is not offered.
        ("Beach Reading | Beacon Press", "Bombshell", PAGE_URL, ""),
        # A heading that only names the site is never offered as the book's title.
        ("Bombshell | Example Books", "Example Books", "https://www.examplebooks.com/bombshell", ""),
        # The heading and the <title> are compared after NFC normalization.
        ("Beacon Press: Alai\u0308s", "Ala\u00efs", PAGE_URL, "Ala\u00efs"),
    ],
)
def test_the_row_evidence_heading_is_offered_only_when_the_page_title_names_it(
    tmp_path: Path, page_title: str, heading: str, url: str, expected: str
) -> None:
    html = _aspnet_page(page_title, f'<h1>{heading}</h1><div id="description">{BLURB}</div>')

    source = _fetch_inline(tmp_path, html, url=url)

    assert source.heading_title == expected
    # The page title itself is never replaced by the heading.
    assert source.title == _fetch_inline(tmp_path, html, url=url, origin="discovery").title


def test_a_heading_inside_a_related_books_container_is_not_the_page_heading(tmp_path: Path) -> None:
    html = _aspnet_page(
        "Beacon Press: Bombshell",
        '<div class="related-products"><h1>Beach Reading</h1></div><h1>Bombshell</h1>'
        f'<div id="description">{BLURB}</div>',
    )

    assert _fetch_inline(tmp_path, html).heading_title == "Bombshell"


def test_a_related_books_container_inside_the_row_description_container_is_not_subject_text() -> None:
    html = (
        '<html><body><div id="description">The book itself.'
        '<div class="related-products">OTHER BOOK BLURB by Jane Roe</div>'
        "More about the book itself.</div></body></html>"
    )
    parser = _PageEvidenceParser(row_evidence_page=True)
    parser.feed(html)
    parser.finish()

    assert parser.detail_subject_parts == ["The book itself.", "More about the book itself."]


def test_a_closed_form_nested_in_the_page_form_stays_skipped() -> None:
    html = (
        '<html><body><form id="aspnetForm"><main><p>Before the search box.</p>'
        '<form id="search"><p>Search the catalogue</p></form>'
        "<p>After the search box.</p></main></form></body></html>"
    )
    parser = _PageEvidenceParser(row_evidence_page=True)
    parser.feed(html)
    parser.finish()

    assert parser.paragraph_parts == ["Before the search box.", "After the search box."]


# Round 2 of the review: on a row evidence page the new rules may only add
# evidence. A page that grounds on origin/main must still ground.

NAMING_BLURB = (
    "In this explosive investigation Saskia Alaïs exposes the hidden machinery of the beauty economy and shows how "
    "pretty privilege has hardened into a caste system policed by men, women, algorithms and institutions alike."
)


def _run_page(tmp_path: Path, html: str, *, url: str = PAGE_URL, authors: list[str] | None = None) -> Any:
    page = tmp_path / "page.html"
    page.write_text(html, encoding="utf-8")
    outcome, _ = _run(_candidate("bombshell", evidence_url=url, authors=authors), {url: str(page)})
    return outcome


def _detail_page(title: str, body: str) -> str:
    return f"<html><head><title>{title}</title></head><body>{body}</body></html>"


AUTHOR_LINK_PAGES = {
    # A tab strip whose "Author" tab is itself a link, without a colon.
    "tab-strip": (
        "<h1>Bombshell</h1><ul><li><a href='#d'>Description</a></li><li><a href='#a'>Author</a></li>"
        "<li><a href='#r'>Reviews</a></li></ul>"
    ),
    # A site menu within the byline window of the heading.
    "menu": "<h1>Bombshell</h1><div><a href='/books'>Books</a><a href='/authors'>Authors</a><a href='/events'>Events</a></div>",
    # A quoted reviewer, labelled, inside a blockquote.
    "blockquote": "<h1>Bombshell</h1><blockquote>Great. <span>Author:</span> <a href='/jane'>Jane Roe</a></blockquote>",
    # A labelled link inside list navigation.
    "list": "<h1>Bombshell</h1><ul><li><span>Author:</span> <a href='/jane'>Jane Roe</a></li></ul>",
    # The label text sits inside a link.
    "label-in-link": "<h1>Bombshell</h1><a href='/a'>Author:</a> <a href='/jane'>Jane Roe</a>",
}


@pytest.mark.parametrize("key", sorted(AUTHOR_LINK_PAGES))
def test_an_author_word_that_is_not_a_byline_names_no_book_author(tmp_path: Path, key: str) -> None:
    """Finding 2: only a colon label outside a link, quote or list opens a byline."""
    html = _aspnet_page(
        "Beacon Press: Bombshell", f'{AUTHOR_LINK_PAGES[key]}<div id="description">{NAMING_BLURB}</div>'
    )

    source = _fetch_inline(tmp_path, html)
    outcome = _run_page(tmp_path, html)

    assert source.primary_authors == ()
    assert outcome.outcome == "single_source", outcome.reason_code


def test_a_multi_author_byline_names_every_author(tmp_path: Path) -> None:
    html = _aspnet_page(
        "Beacon Press: Bombshell",
        '<h1>Bombshell</h1><span>Authors: </span><a href="/c?1">Saskia Alaïs</a>, <a href="/c?2">Jane Roe</a>'
        f' and <a href="/c?3">John Doe</a><div id="description">{BLURB}</div>',
    )

    source = _fetch_inline(tmp_path, html)

    assert source.primary_authors == ("Saskia Alaïs", "Jane Roe", "John Doe")
    assert _run_page(tmp_path, html).outcome == "single_source"


def test_a_byline_never_replaces_a_stated_schema_org_author(tmp_path: Path) -> None:
    """A schema.org author takes precedence: the byline only fills an empty author."""
    jsonld = '{"@type": "Book", "name": "Bombshell", "author": {"@type": "Person", "name": "Saskia Alaïs"}}'
    html = (
        f'<html><head><title>Beacon Press: Bombshell</title><script type="application/ld+json">{jsonld}</script>'
        f'</head><body><h1>Bombshell</h1>{BYLINE.format("Jane Roe")}<div id="description">{BLURB}</div></body></html>'
    )

    assert _fetch_inline(tmp_path, html).primary_authors == ("Saskia Alaïs",)


@pytest.mark.parametrize(
    ("og_title", "page_title", "expected"),
    [
        # og:title is the page title compared with the heading when present.
        ("Beacon Press: Bombshell", "Home", "Bombshell"),
        ("Home", "Beacon Press: Bombshell", ""),
    ],
)
def test_the_heading_is_compared_with_og_title_when_present(
    tmp_path: Path, og_title: str, page_title: str, expected: str
) -> None:
    html = (
        f'<html><head><title>{page_title}</title><meta property="og:title" content="{og_title}"></head>'
        f'<body><h1>Bombshell</h1><div id="description">{BLURB}</div></body></html>'
    )

    assert _fetch_inline(tmp_path, html).heading_title == expected


@pytest.mark.parametrize(
    "body",
    [
        '<div class="product-description carousel-item">{blurb}</div>',
        '<div id="bookDescription_feature_div" class="celwidget alsoViewed">{blurb}</div>',
        '<div class="product-description"><div class="rte also-expandable">{blurb}</div></div>',
    ],
)
@pytest.mark.parametrize("row_evidence_page", [False, True])
def test_the_related_guard_never_empties_a_retailer_detail_container(body: str, row_evidence_page: bool) -> None:
    """Finding 4: origin/main reads these detail containers whole, on every page."""
    parser = _PageEvidenceParser(row_evidence_page=row_evidence_page)
    parser.feed(f"<html><body>{body.format(blurb=BLURB)}</body></html>")
    parser.finish()

    assert parser.detail_subject_parts == [BLURB]


@pytest.mark.parametrize("container", ['class="product-description"', 'id="description"'])
def test_an_unclosed_related_paragraph_never_hides_the_rest_of_the_blurb(container: str) -> None:
    html = f'<html><body><div {container}><p class="similar-note">Note<p>First<p>Second</div></body></html>'
    parser = _PageEvidenceParser(row_evidence_page=True)
    parser.feed(html)
    parser.finish()

    assert parser.detail_subject_parts == ["Note", "First", "Second"]


def test_an_empty_first_heading_closes_at_its_own_end_tag() -> None:
    """Finding 5: an image logo <h1> neither swallows text nor becomes the heading."""
    parser = _PageEvidenceParser(row_evidence_page=True)
    parser.feed('<html><body><h1><img src="logo.png"></h1><p>hello</p><h1>Bombshell</h1></body></html>')
    parser.finish()

    assert parser.heading_parts == ["Bombshell"]


def test_a_heading_with_a_format_label_fails_closed(tmp_path: Path) -> None:
    """A heading that adds a format to the title is not named by the page title, so it is not offered."""
    html = _aspnet_page(
        "Beacon Press: Bombshell",
        f'<h1><a href="/b">Bombshell</a> <small>Paperback</small></h1><div id="description">{BLURB}</div>',
    )

    source = _fetch_inline(tmp_path, html)

    assert source.heading_title == ""
    assert _run_page(tmp_path, html).reason_code == "title_mismatch"


def _fixture_pages() -> list[Path]:
    root = Path(__file__).parent / "fixtures"
    return sorted(path for path in root.rglob("*.html") if path.parent != FIXTURES)


@pytest.mark.parametrize("page", _fixture_pages(), ids=lambda path: str(path.relative_to(path.parents[1])))
def test_every_other_fixture_page_reads_the_same_title_and_subject_as_row_evidence(page: Path) -> None:
    """The row evidence reading adds evidence only for the Beacon pages' shape.

    Every other committed HTML fixture yields the same title, subject,
    authors and author evidence as a row evidence page as when found by
    search: either its ordinary reading has subject text and is kept as it
    is, or the second reading finds nothing more on it.
    """
    url = "https://www.example.org/book"
    files = {url: str(page)}

    def read(origin: str) -> tuple[Any, ...]:
        try:
            source = _fetched(url, origin=origin, files=files)
        except BoundedHTTPError as error:
            return "refused", str(error)
        return (
            source.title,
            source.subject_text,
            source.display_text,
            source.primary_authors,
            source.states_book_author,
            source.author_evidence_text,
            source.identity_evidence_text,
        )

    assert read("row_evidence") == read("discovery")


@pytest.mark.parametrize("stated_by", ["schema.org", "byline"])
def test_a_byline_author_disagreeing_with_the_row_weighs_like_a_schema_org_author(
    tmp_path: Path, stated_by: str
) -> None:
    """A stated book author that is not the row's author refutes the page, though the blurb names the row's author.

    That is how origin/main already weighs a schema.org author, so the byline,
    which is read only where no other author is stated, behaves the same.
    """
    jsonld = '{"@type": "Book", "name": "Bombshell", "author": {"@type": "Person", "name": "Jane Roe"}}'
    head = f'<script type="application/ld+json">{jsonld}</script>' if stated_by == "schema.org" else ""
    byline = BYLINE.format("Jane Roe") if stated_by == "byline" else ""
    html = (
        f"<html><head><title>Beacon Press: Bombshell</title>{head}</head><body>"
        f'<h1>Bombshell</h1>{byline}<div id="description">{NAMING_BLURB}</div></body></html>'
    )

    assert _run_page(tmp_path, html).reason_code == "author_mismatch"


# Round 3 of the review: the row evidence reading is a fallback. A row
# evidence page whose ordinary reading has subject text is read exactly as
# origin/main reads it. The expected values below are what origin/main's
# fetcher and stage produce for each page.

PRESS_URL = "https://www.examplepress.com/bombshell"
OTHER_BOOK_BLURB = (
    "Also this season: a sweeping history of the Atlantic cod fishery and the coastal towns it built and broke, "
    "told through three centuries of logbooks, court records and family letters by Jane Roe."
)
SCHEMA_AUTHOR = (
    '<script type="application/ld+json">'
    '{"@type": "Book", "name": "Bombshell", "author": {"@type": "Person", "name": "Saskia Alaïs"}}</script>'
)
READABLE_PAGES = {
    # A1: a format line in id="description"; the blurb is a main paragraph.
    "A1-format-line": (
        _detail_page(
            "Bombshell by Saskia Alaïs | Example Press",
            f'<main><h1>Bombshell</h1><div id="description">Paperback, 320 pages, $18.95</div><p>{BLURB}</p></main>',
        ),
        BLURB,
        ("Saskia Alaïs",),
    ),
    # A1: the blurb is og:description; id="description" holds only its label.
    "A1-label-only": (
        "<html><head><title>Bombshell | Example Press</title>"
        f'{SCHEMA_AUTHOR}<meta property="og:description" content="{BLURB}"></head>'
        '<body><h1>Bombshell</h1><div id="description"><h2>Description</h2></div></body></html>',
        BLURB,
        ("Saskia Alaïs",),
    ),
    # B1: link texts after an "Author:" label that name nobody.
    "B1-about-the-author": (
        _detail_page(
            "Bombshell | Example Press",
            f'<main><h1>Bombshell</h1><span>Author: </span><a href="#bio">About the author</a><p>{NAMING_BLURB}</p></main>',
        ),
        NAMING_BLURB,
        (),
    ),
    "B1-role-in-link": (
        _detail_page(
            "Bombshell | Example Press",
            f'<main><h1>Bombshell</h1>Author: <a href="/c/1">Saskia Alaïs (Author)</a><p>{NAMING_BLURB}</p></main>',
        ),
        NAMING_BLURB,
        (),
    ),
    "B1-see-all": (
        _detail_page(
            "Bombshell | Example Press",
            f'<main><h1>Bombshell</h1><span>Authors:</span> <a href="/authors">See all</a><p>{NAMING_BLURB}</p></main>',
        ),
        NAMING_BLURB,
        (),
    ),
    # B2: an og:description blurb beside a non-blurb id="description".
    "B2-og-blurb": (
        f'<html><head><title>Bombshell | Example Press</title><meta property="og:description" content="{NAMING_BLURB}">'
        '</head><body><h1>Bombshell</h1><div id="description"><p>Ships in 3-5 business days. Returns accepted '
        "within 30 days of delivery.</p></div></body></html>",
        NAMING_BLURB,
        (),
    ),
    # B3: a head meta description, and body text inside aspnetForm contradicting it.
    "B3-meta-and-form": (
        f'<html><head><title>Bombshell | Example Press</title><meta name="description" content="{NAMING_BLURB}">'
        '</head><body><form id="aspnetForm"><main><span itemprop="author">Jane Roe</span>'
        f"<p>{OTHER_BOOK_BLURB}</p></main></form></body></html>",
        NAMING_BLURB,
        (),
    ),
    # B4: an unclosed related list in id="description", then the real container.
    "B4-unclosed-related-list": (
        _detail_page(
            "Bombshell | Example Press",
            f'<div id="description"><ul class="related"><li>{OTHER_BOOK_BLURB}</li>{NAMING_BLURB}</div>'
            f'<div class="product-description">{NAMING_BLURB}</div>',
        ),
        NAMING_BLURB,
        (),
    ),
    # Round 2: a logo or widget <h1> before a product-description blurb.
    "logo-heading": (
        _detail_page(
            "Bombshell | Example Press Books",
            f'<div class="logo"><h1>Example Press Books</h1></div><div class="product-description">{NAMING_BLURB}</div>',
        ),
        NAMING_BLURB,
        (),
    ),
    # Round 2: the page title names the author beside a bare heading.
    "author-in-page-title": (
        _detail_page(
            "Bombshell: How Beauty Rules, Saskia Alaïs - Example Press",
            f'<h1>Bombshell</h1><div class="product-description">{BLURB}</div>',
        ),
        BLURB,
        (),
    ),
}


def _source_fields(source: FetchedSource) -> dict[str, Any]:
    return {field.name: getattr(source, field.name) for field in dataclasses.fields(source)}


@pytest.mark.parametrize("key", sorted(READABLE_PAGES))
def test_a_row_evidence_page_the_ordinary_reading_can_read_is_read_as_on_origin_main(tmp_path: Path, key: str) -> None:
    """Every field, heading and byline included, equals the page read as a discovered page."""
    html, subject, authors = READABLE_PAGES[key]

    row = _fetch_inline(tmp_path, html, url=PRESS_URL)
    found = _fetch_inline(tmp_path, html, url=PRESS_URL, origin="discovery")

    assert row.subject_text == subject
    assert row.primary_authors == authors
    assert row.states_book_author == bool(authors)
    assert row.heading_title == ""
    assert {**_source_fields(row), "origin": ""} == {**_source_fields(found), "origin": ""}
    outcome = _run_page(tmp_path, html, url=PRESS_URL)
    assert (outcome.outcome, outcome.reason_code) == ("single_source", "")


KIRKUS_URL = "https://www.kirkusreviews.com/book-reviews/saskia-alais/bombshell/"
KIRKUS_PAGE = (
    f"<html><head><title>BOMBSHELL | Kirkus Reviews</title>{SCHEMA_AUTHOR}</head><body><main><p>"
    "In this reported polemic, Saskia Alaïs traces how beauty standards were manufactured and sold worldwide, "
    "from skin-lightening creams to cosmetic surgery tourism, arguing that the industry's profits depend on "
    "women's anxiety about their looks and their bodies at every age.</p></main></body></html>"
)


class KirkusDiscovery:
    def __init__(self) -> None:
        self.classifier = committed_source_classifier()

    def discover(self, _: Any, **__: Any) -> list[DiscoveryResult]:
        classification = self.classifier.classify(KIRKUS_URL)
        return [
            DiscoveryResult.from_mapping(
                {**classification, "url": KIRKUS_URL, "origin": "discovery", "source_language": "en"}
            )
        ]


@pytest.mark.parametrize("key", ["B1-about-the-author", "B1-role-in-link", "B1-see-all"])
def test_a_non_name_byline_beside_a_good_discovered_source_still_grounds(tmp_path: Path, key: str) -> None:
    """B1 with one good discovered source: origin/main grounds on both pages."""
    page = tmp_path / "page.html"
    page.write_text(READABLE_PAGES[key][0], encoding="utf-8")
    kirkus = tmp_path / "kirkus.html"
    kirkus.write_text(KIRKUS_PAGE, encoding="utf-8")
    stage = GroundedDescriptionStage(
        KirkusDiscovery(),
        BoundedHTTPFetcher(
            transport=FixtureTransport({PRESS_URL: str(page), KIRKUS_URL: str(kirkus)}), min_host_interval_seconds=0
        ),
        Synthesizer(),
        max_workers=1,
    )
    artifact = stage.run(
        [_candidate("bombshell", evidence_url=PRESS_URL)],
        operation_id="issue-1208",
        operation_date="2026-11-26",
        force_candidates=True,
        history=[],
    )
    outcome = artifact.outcomes[0]

    assert (outcome.outcome, outcome.reason_code) == ("grounded", "")
    assert [source.canonical_url for source in outcome.research_sources] == [PRESS_URL, KIRKUS_URL]


# Within the fallback reading itself.


def test_a_site_name_meta_author_leaves_the_byline_its_author_slot(tmp_path: Path) -> None:
    """C1: the site-metadata filter runs before the byline decides the author slot is empty."""
    html = (
        '<html><head><title>Beacon Press: Bombshell</title><meta name="author" content="Beacon Press">'
        '<meta property="og:site_name" content="Beacon Press"></head><body><form id="aspnetForm">'
        f'<h1>Bombshell</h1>{BYLINE.format("Saskia Alaïs")}<div id="description">{BLURB}</div></form></body></html>'
    )

    source = _fetch_inline(tmp_path, html)

    assert source.primary_authors == ("Saskia Alaïs",)
    assert _run_page(tmp_path, html).outcome == "single_source"


@pytest.mark.parametrize(
    ("byline", "expected"),
    [
        # A trailing "(Author)" is the role, not the name.
        ('<span>Author: </span><a href="/c?1">Saskia Alaïs (Author)</a>', ("Saskia Alaïs",)),
        # A link to a place on this page is a section, not the author's page.
        ('<span>Author: </span><a href="#bio">Saskia Alaïs</a>', ()),
        # Calls to action and section labels name nobody.
        ('<span>Author: </span><a href="/c?1">About the author</a>', ()),
        ('<span>Authors: </span><a href="/authors">See all</a>', ()),
        ('<span>Author: </span><a href="/c?1">View profile</a>', ()),
        # Another role in parentheses is not this book's author.
        ('<span>Author: </span><a href="/c?1">Jane Roe (Editor)</a>', ()),
        # One refused link refuses the whole byline.
        ('<span>Authors: </span><a href="/c?1">Saskia Alaïs</a>, <a href="/c?2">See all</a>', ()),
    ],
)
def test_a_byline_link_that_is_not_a_name_gives_the_page_no_byline(
    tmp_path: Path, byline: str, expected: tuple[str, ...]
) -> None:
    html = _aspnet_page("Beacon Press: Bombshell", f'<h1>Bombshell</h1>{byline}<div id="description">{BLURB}</div>')

    source = _fetch_inline(tmp_path, html)

    assert source.primary_authors == expected
    assert source.states_book_author == bool(expected)


def test_a_byline_after_a_heading_that_is_not_offered_names_no_author(tmp_path: Path) -> None:
    """The byline follows only the heading the page title names, never any first <h1>."""
    html = _aspnet_page(
        "Beacon Press: Bombshell",
        f'<h1>Beach Reading</h1>{BYLINE.format("Jane Roe")}<div id="description">{BLURB}</div>',
    )

    source = _fetch_inline(tmp_path, html)

    assert source.heading_title == ""
    assert source.primary_authors == ()
    assert not source.states_book_author


def test_a_related_list_left_open_never_outlives_the_row_description_container() -> None:
    """B4 in the row evidence reading: a later detail container keeps its text."""
    html = (
        f'<html><body><div id="description">The book itself.<ul class="related"><li>{OTHER_BOOK_BLURB}</li></div>'
        '<div class="product-description">More about the book itself.</div></body></html>'
    )
    parser = _PageEvidenceParser(row_evidence_page=True)
    parser.feed(html)
    parser.finish()

    assert parser.detail_subject_parts == ["The book itself.", "More about the book itself."]

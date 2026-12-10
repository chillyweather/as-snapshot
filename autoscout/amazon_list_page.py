"""One Amazon Best Sellers list page, read into its positions and cards or failed with a reason code (#1319).

A list page covers 50 ranks. It embeds the identifier and rank of all 50
positions in one attribute, ``data-client-recs-list``, and sends finished
cards (title, author, star rating, number of ratings) for the first 30 of
them; the browser loads the rest through a request the pass never makes.

The function here is pure: a page body in, a :class:`ParsedPage` or a
:class:`PageFailure` out. It fails closed: a page that is a refusal, names
another category, embeds a broken rank range or sends cards that disagree with
the embedded list is never read as a list, so "zero books" is never stored for
a refusal.

What depends on the site's language (the heading, the rating text, the number
format) is selected by marketplace in :data:`MARKETPLACE_RULES`; only
``amazon.com`` has rules.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import parse_qs
from urllib.parse import urlsplit

from autoscout.isbn_completion import isbn13
from autoscout.kept_within import kept_within
from autoscout.source_collectors.base import likely_blocked_response

POSITIONS_PER_PAGE = 50
CARDS_PER_PAGE = 30
# A bot-check page is a few kilobytes; a list page, even trimmed, is over a hundred.
SMALL_PAGE_BYTES = 20_000

REFUSED = "amazon_refused"
WRONG_HEADING = "amazon_wrong_heading"
RANK_GAP = "amazon_rank_gap"
CARD_COUNT = "amazon_card_count"
CARD_MISMATCH = "amazon_card_mismatch"
CARD_INCOMPLETE = "amazon_card_incomplete"
MALFORMED = "amazon_malformed"
TRUNCATED = "amazon_truncated"
MARKETPLACE_UNSUPPORTED = "amazon_marketplace_unsupported"

PRINT = "print"
OTHER = "other"


@dataclass(frozen=True)
class MarketplaceRules:
    """The parts of a list page that follow the site's language."""

    heading_prefix: str
    # The star rating's own text; group 1 is the rating, written with ``decimal_separator``.
    rating_text: re.Pattern[str]
    decimal_separator: str
    # The number of ratings, with its thousands separators, as the card shows it.
    ratings_count_text: re.Pattern[str]
    thousands_separator: str


MARKETPLACE_RULES: Mapping[str, MarketplaceRules] = {
    "amazon.com": MarketplaceRules(
        heading_prefix="Best Sellers in ",
        rating_text=re.compile(r"(\d(?:\.\d)?) out of 5 stars"),
        decimal_separator=".",
        ratings_count_text=re.compile(r"\d{1,3}(?:,\d{3})*"),
        thousands_separator=",",
    ),
}


def has_rules(marketplace: str) -> bool:
    """Whether the pages of *marketplace* can be read; a list on any other marketplace is never requested."""
    return marketplace in MARKETPLACE_RULES


@dataclass(frozen=True)
class Position:
    """One embedded position: the rank and the Amazon identifier exactly as the page gives it."""

    rank: int
    identifier: str

    @property
    def isbn13(self) -> str | None:
        """The ISBN-13 of a print book, whose identifier is a valid ISBN-10; ``None`` for a Kindle or audio item."""
        return isbn13(self.identifier) or None

    @property
    def kind(self) -> str:
        return PRINT if self.isbn13 else OTHER


@dataclass(frozen=True)
class Card:
    """What a card shows; rating and count are ``None`` when the card shows no rating."""

    rank: int
    identifier: str
    title: str
    author: str | None
    rating: str | None
    ratings_count: int | None


@dataclass(frozen=True)
class ParsedPage:
    positions: tuple[Position, ...]
    cards: tuple[Card, ...]


@dataclass(frozen=True)
class PageFailure:
    reason_code: str
    detail: str


def first_rank(page_number: int) -> int:
    return (page_number - 1) * POSITIONS_PER_PAGE + 1


# The bot-check page's own comment; a book's title or blurb may say "automated access" on a list page.
_AUTOMATED_ACCESS_NOTICE = "to discuss automated access to amazon data"


def is_refusal(body: str) -> bool:
    """Whether *body* is a refusal, whatever its HTTP status and whether or not it was cut short.

    Amazon answers a refused request with HTTP 200 and a small page holding a
    form to ``/errors_page/validateCaptcha`` and the comment "To discuss
    automated access to Amazon data", a shape the shared blocked-response
    detection does not know. A body is a refusal when it carries one of those
    markers or a shape :func:`likely_blocked_response` knows, or when it is
    not blank, under :data:`SMALL_PAGE_BYTES` and embeds no position list: the
    opening bytes of a cut bot-check page carry no marker yet. A blank body
    (no answer, or an empty one) is no refusal.
    """
    lowered = body.lower()
    return (
        "/errors_page/validatecaptcha" in lowered
        or _AUTOMATED_ACCESS_NOTICE in lowered
        or likely_blocked_response(body)
        or (bool(body.strip()) and len(body.encode("utf-8")) < SMALL_PAGE_BYTES and not _RECS_LIST.search(body))
    )


_RECS_LIST = re.compile(r'\bdata-client-recs-list="([^"]*)"')
_HEADING = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_CARD_START = re.compile(r'<div\b[^>]*\bid="gridItemRoot"')
_GRID_END = "</ol>"
_IDENTIFIER = re.compile(r"[0-9A-Z]{10}")
_CARD_RANK = re.compile(r"#(\d+)")


def parse_page(body: str, *, marketplace: str, expected_heading: str, page_number: int) -> ParsedPage | PageFailure:
    """Read one list page of *page_number* (1 or 2), or fail it with a reason code.

    The page passes only when it is no refusal shape and not blank, an ``<h1>`` names the
    configured category, the embedded list holds the contiguous ranks of the
    page from its first rank (fewer than 50 only for a category that ends on
    this page, so only when the page links to no next page), and the page
    sends one card for each of its first ``min(30, embedded)`` positions, in
    rank order, each with an identifier, a title and a rank, and the embedded
    identifier at that rank, in a grid that closes. A body that ends before
    the grid's closing ``</ol>`` was cut: whatever its cards so far pass, it
    fails, as ``amazon_truncated`` when they all pass.
    """
    return _parsed_page(body, marketplace, expected_heading, page_number)


# The same page is read again when a pass is repeated in one process, as the
# suite does with its recorded pages (#1341). The answer depends on the
# arguments alone and is frozen, so a remembered one is the same answer.
# Eight pages and their cards: about 15 MiB for pages of 976 KB. What a page
# keeps is weighed, and the eight are kept within 16 MiB (``kept_within``),
# whatever a page holds; a heavier page is parsed again each time.
@kept_within(16 * 2**20, 8)
def _parsed_page(body: str, marketplace: str, expected_heading: str, page_number: int) -> ParsedPage | PageFailure:
    rules = MARKETPLACE_RULES.get(marketplace)
    if rules is None:
        return PageFailure(MARKETPLACE_UNSUPPORTED, f"no page rules for {marketplace}")
    if is_refusal(body):
        return PageFailure(REFUSED, "the page is a bot check")
    if not body.strip():
        return PageFailure(MALFORMED, "the page is empty")
    recs = _RECS_LIST.findall(body)
    headings = [" ".join(html.unescape(_TAG.sub(" ", heading)).split()) for heading in _HEADING.findall(body)]
    category_headings = [heading for heading in headings if heading.startswith(rules.heading_prefix)]
    if category_headings != [rules.heading_prefix + expected_heading]:
        return PageFailure(WRONG_HEADING, "the page heading does not name the configured category")
    if len(recs) != 1:
        return PageFailure(MALFORMED, f"the page embeds {len(recs)} position lists, not one")
    positions = _positions(recs[0])
    if isinstance(positions, PageFailure):
        return positions
    expected = list(range(first_rank(page_number), first_rank(page_number) + len(positions)))
    if not positions or [position.rank for position in positions] != expected:
        return PageFailure(RANK_GAP, "the embedded ranks are not the page's contiguous range")
    if len(positions) < POSITIONS_PER_PAGE and _links_to_page(body, page_number + 1):
        return PageFailure(RANK_GAP, "the page embeds fewer than 50 ranks but links to a next page")
    grid, grid_closes = _grid(body)
    cards = _cards(grid, rules)
    if isinstance(cards, PageFailure):
        return cards
    if len(cards) != min(CARDS_PER_PAGE, len(positions)):
        return PageFailure(CARD_COUNT, f"the page sends {len(cards)} cards for {len(positions)} positions")
    for position, card in zip(positions, cards, strict=False):
        if not card.identifier or not card.title or card.rank <= 0:
            return PageFailure(CARD_INCOMPLETE, f"the card at place {position.rank} lacks an identifier, title or rank")
        if (card.rank, card.identifier) != (position.rank, position.identifier):
            return PageFailure(CARD_MISMATCH, f"the card at place {position.rank} differs from the embedded list")
    if not grid_closes:
        return PageFailure(TRUNCATED, "the page ends before its card grid closes")
    return ParsedPage(positions=tuple(positions), cards=tuple(cards))


def _positions(attribute: str) -> list[Position] | PageFailure:
    try:
        entries = json.loads(html.unescape(attribute))
    except ValueError:
        return PageFailure(MALFORMED, "the embedded list is not JSON")
    if not isinstance(entries, list) or len(entries) > POSITIONS_PER_PAGE:
        return PageFailure(MALFORMED, "the embedded list is not a list of at most 50 entries")
    positions = []
    for entry in entries:
        identifier = entry.get("id") if isinstance(entry, dict) else None
        metadata = entry.get("metadataMap") if isinstance(entry, dict) else None
        rank = metadata.get("render.zg.rank") if isinstance(metadata, dict) else None
        if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier):
            return PageFailure(MALFORMED, "an embedded entry has no identifier of ten letters and digits")
        if not isinstance(rank, str) or not rank.isascii() or not rank.isdigit():
            return PageFailure(MALFORMED, "an embedded entry has no rank")
        positions.append(Position(rank=int(rank), identifier=identifier))
    return positions


_HREF = re.compile(r'\bhref="([^"]*)"')


# A list address on either route Amazon serves the Best Sellers lists from.
_LIST_ROUTES = ("/zgbs/", "/gp/bestsellers/")


def _links_to_page(body: str, page_number: int) -> bool:
    """Whether a pagination link on the page (a list address with a page) asks for list page *page_number*.

    Only hrefs to a list address (on the ``/zgbs/`` or the ``/gp/bestsellers/``
    route) with a ``pg`` are pagination; any other link is not looked at, and
    a pagination href that does not parse is no link.
    """
    for href in _HREF.findall(body):
        href = html.unescape(href)
        if not any(route in href for route in _LIST_ROUTES) or "pg=" not in href:
            continue
        try:
            query = urlsplit(href).query
        except ValueError:
            continue
        if str(page_number) in parse_qs(query).get("pg", []):
            return True
    return False


def _grid(body: str) -> tuple[str, bool]:
    """The card grid that follows the embedded list, up to its closing ``</ol>``, and whether it closes."""
    grid_start = _RECS_LIST.search(body)
    assert grid_start is not None
    grid_end = body.find(_GRID_END, grid_start.end())
    if grid_end < 0:
        return body[grid_start.end() :], False
    return body[grid_start.end() : grid_end], True


def _cards(grid: str, rules: MarketplaceRules) -> list[Card] | PageFailure:
    """The cards of *grid*, in page order."""
    starts = [match.start() for match in _CARD_START.finditer(grid)]
    cards = []
    for start, end in zip(starts, [*starts[1:], len(grid)], strict=True):
        card = _card(grid[start:end], rules)
        if isinstance(card, PageFailure):
            return card
        cards.append(card)
    return cards


_VOID_ELEMENTS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)


class _CardReader(HTMLParser):
    """The text of one card, each run with the classes of every element around it."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.identifier = ""
        self.texts: list[tuple[str, tuple[frozenset[str], ...], int | None]] = []
        self._open: list[tuple[str, frozenset[str], int | None]] = []
        self._links = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if not self.identifier and attributes.get("data-asin"):
            self.identifier = str(attributes["data-asin"])
        if tag in _VOID_ELEMENTS:
            return
        link = None
        if tag == "a" and attributes.get("role") == "link":
            link = self._links
            self._links += 1
        self._open.append((tag, frozenset(str(attributes.get("class") or "").split()), link))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.identifier and dict(attrs).get("data-asin"):
            self.identifier = str(dict(attrs)["data-asin"])

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._open) - 1, -1, -1):
            if self._open[index][0] == tag:
                del self._open[index:]
                return

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if not text:
            return
        links = [link for _, _, link in self._open if link is not None]
        self.texts.append((text, tuple(classes for _, classes, _ in self._open), links[-1] if links else None))


def _card(markup: str, rules: MarketplaceRules) -> Card | PageFailure:
    reader = _CardReader()
    reader.feed(markup)
    reader.close()

    def within(classes: tuple[frozenset[str], ...], *names: str) -> bool:
        return any(set(names) <= element for element in classes)

    rank_text = " ".join(text for text, classes, _ in reader.texts if within(classes, "zg-bdg-text"))
    rank_match = _CARD_RANK.fullmatch(rank_text)
    title_index = next((index for index, (_, _, link) in enumerate(reader.texts) if link == 0), None)
    title = " ".join(text for text, _, link in reader.texts if link == 0)
    # The author row follows the title; the format row beside it is secondary text.
    author = next(
        (
            text
            for text, classes, link in reader.texts[(title_index or 0) + 1 :]
            if link is None and within(classes, "a-row", "a-size-small") and not within(classes, "a-color-secondary")
        ),
        None,
    )
    rating_texts = [text for text, classes, _ in reader.texts if within(classes, "a-icon-alt")]
    count_texts = [
        text
        for text, classes, _ in reader.texts
        if within(classes, "a-icon-row") and within(classes, "a-size-small") and not within(classes, "a-icon-alt")
    ]
    rating = ratings_count = None
    if rating_texts or count_texts:
        rating_match = rules.rating_text.fullmatch(" ".join(rating_texts))
        count_text = " ".join(count_texts)
        if rating_match is None or not rules.ratings_count_text.fullmatch(count_text):
            return PageFailure(MALFORMED, "a card shows a rating in a form the rules do not read")
        rating = rating_match.group(1).replace(rules.decimal_separator, ".")
        ratings_count = int(count_text.replace(rules.thousands_separator, ""))
    return Card(
        rank=int(rank_match.group(1)) if rank_match else 0,
        identifier=reader.identifier,
        title=title if title_index is not None else "",
        author=author,
        rating=rating,
        ratings_count=ratings_count,
    )

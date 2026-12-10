"""Keep only the books a page lists under its declared category headings (Issue #1205).

Some agent-extracted pages list several categories side by side, and only
some of them are the source's books. The National Book Critics Circle page
lists Nonfiction beside Poetry, and repeats every heading for its winners,
finalists and longlist. The extractor's own category label is not evidence:
it can call a novel Nonfiction. The page is.

A source declares ``page_category_allowlist``, the exact headings whose books
it collects. After extraction, code reads the captured page and keeps an
entry only when one row under a declared heading states its title and its
author. The stored category is that heading, whatever the entry said.

- A section runs from its heading to the next heading of the same or a higher
  level, and never past the element that holds the heading. Every heading of
  a declared heading's level is a section boundary, declared or not, so the
  text of an undeclared category is out of reach.
- A row is a list item or table row of the section. Where a section sets its
  books as bare elements, a row starts at each deeper heading, which must then
  itself state the author or the title. What follows a row's heading, bare or
  inside a row or wrapper, belongs to that heading: a list without headings
  of its own gives no row of the section, and a still deeper heading ends it.
- The title and the author are the first two things a row states, in either
  order, so a publisher after them is never the title or the author. Text set
  beside the elements counts too. Only a "by" or a translator credit may stand
  before or between them.
- A hidden element states nothing. A hidden heading or label still ends what
  stands before it, at any level: what follows is not known to belong to it.

Every declared heading must be on the page. A page without one of them
refuses the source by name, and so does an extraction none of whose entries
stands under a declared heading.

The filter's own drops are deliberate. A book of another category, or a second
entry for a row that is already kept, is the correct outcome and counts
against no completeness check. An entry no row of the page states is not: it
is a failed row like any other. A book of another category counts neither way
wherever rows are counted, so one the artifact gate or the collector drops for
another reason is recorded under the category's reason too.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from functools import lru_cache
from functools import wraps
from html.parser import HTMLParser
from typing import Any
from typing import ParamSpec
from typing import TypeVar
from typing import cast

from autoscout.author_grounding import person_forms
from autoscout.identity import normalize_author_identity
from autoscout.identity import normalize_work_title
from autoscout.kept_within import kept_within
from autoscout.source_metadata import PAGE_CATEGORY_ALLOWLIST_FIELD as ALLOWLIST_FIELD
from autoscout.source_metadata import PAGE_CATEGORY_HEADING_MISSING as REASON_HEADING_MISSING
from autoscout.source_page_identity import _HEADING_TAGS
from autoscout.source_page_identity import _VOID_TAGS
from autoscout.source_page_identity import _element_is_hidden
from autoscout.source_page_identity import normalize_visible_text

# The extraction methods whose entries come from an agent reading a page.
AGENT_EXTRACTION_METHODS: frozenset[str] = frozenset(
    {"agent-extraction", "agent-extraction-replay", "agent-extraction-live", "codex-extraction-replay"}
)

# Source fields whose mentions are collected without reading a captured page.
_UNCHECKED_MENTION_FIELDS = (
    "fixture_candidates",
    "collector_mentions",
    "recorded_mentions_file",
    "recorded_mentions_files",
)
# A source whose declaration cannot be applied to every mention it would collect.
REASON_UNUSABLE_DECLARATION = "page_category_declaration_unusable"

REASON_NO_GROUNDED_ENTRY = "page_category_no_grounded_entry"

DROP_OTHER_CATEGORY = "page_category_not_declared"
DROP_DUPLICATE_ROW = "page_category_row_already_kept"
DROP_UNGROUNDED = "page_category_row_not_found"
# Correct outcomes of the filter, left out of every count that measures loss.
DELIBERATE_DROPS: frozenset[str] = frozenset({DROP_OTHER_CATEGORY, DROP_DUPLICATE_ROW})

# The debug metadata of a filtered run, and the deliberate drops inside it.
DEBUG_FIELD = "page_category"
DELIBERATE_COUNT_FIELD = "deliberate_drop_count"

_ROW_TAGS = frozenset({"li", "tr"})
_LIST_TAGS = frozenset({"ul", "ol", "menu", "table"})
# Deeper than any page is written; a page this deep is refused, not half read.
MAX_DEPTH = 200
_CLOSES_PARAGRAPH = frozenset(
    {"address", "article", "aside", "blockquote", "div", "dl", "figure", "footer", "form", "header", "hr", "main"}
    | {"nav", "ol", "p", "pre", "section", "table", "ul", *_HEADING_TAGS}
)
_BLOCK_TAGS = (_CLOSES_PARAGRAPH - {"p"}) | _ROW_TAGS | {"td", "th", "body"}
_TRANSLATOR_CLAUSE = re.compile(r"[,;(]?\s*\btranslated\b(?:\s+from\b.*?)?\s+by\s+(?P<translators>.+)$", re.IGNORECASE)
_BYLINE = re.compile(r"^\s*by[:\s]\s*", re.IGNORECASE)
_PEOPLE_SEPARATOR = re.compile(r"\s+and\s+|[,;&/]", re.IGNORECASE)


class PageCategoryError(ValueError):
    """A page or an extraction the declared categories refuse, with its stable reason."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


def declared_headings(source: Mapping[str, Any]) -> tuple[str, ...]:
    """The declared category headings, or an empty tuple when the source declares none.

    A present but unusable declaration raises: it must never read as "keep every entry".
    """
    if ALLOWLIST_FIELD not in source:
        return ()
    error = _shape_error(source[ALLOWLIST_FIELD])
    if error:
        raise PageCategoryError(REASON_HEADING_MISSING, error)
    return tuple(heading.strip() for heading in source[ALLOWLIST_FIELD])


def _shape_error(value: object) -> str:
    if (
        not isinstance(value, list)
        or not value
        or any(not isinstance(heading, str) or not normalize_visible_text(heading) for heading in value)
    ):
        return f"{ALLOWLIST_FIELD} must be a non-empty list of nonblank headings"
    if len({normalize_visible_text(heading) for heading in value}) != len(value):
        return f"{ALLOWLIST_FIELD} must not repeat a heading"
    return ""


def validate_declaration(source: Mapping[str, Any]) -> str:
    """Return an error naming an unusable declaration, or ``""``."""
    if ALLOWLIST_FIELD not in source:
        return ""
    error = _shape_error(source[ALLOWLIST_FIELD])
    if error:
        return error
    from autoscout.source_collectors.base import contract_family

    if contract_family(dict(source)) != "generic":
        return f"{ALLOWLIST_FIELD} applies only to a source without a contract family"
    unchecked = [name for name in _UNCHECKED_MENTION_FIELDS if source.get(name)]
    if unchecked:
        return f"{ALLOWLIST_FIELD} does not allow mentions without a captured page: {', '.join(unchecked)}"
    # The portfolio carries the declaration and an overlay adds the method.
    method = str(source.get("extraction_method", "")).strip()
    if method and method not in AGENT_EXTRACTION_METHODS:
        return f"{ALLOWLIST_FIELD} applies only to agent extraction, not to {method}"
    return ""


@dataclass(frozen=True)
class RowField:
    """The text of one element of a row, and which of the row's texts it covers."""

    text: str
    start: int
    end: int

    def holds(self, other: RowField) -> bool:
        return self != other and self.start <= other.start and other.end <= self.end


@dataclass(frozen=True)
class PageRow:
    """One row under one category heading: each text it sets, and each element that sets text itself."""

    category: str
    texts: tuple[str, ...]
    fields: tuple[RowField, ...]
    # The heading inside the row. It must be the row's author or title, so a
    # heading that names something else never lends its text to the section.
    heading: str = ""

    def states(self, title: str, authors: Sequence[str]) -> bool:
        """Whether this title and these authors are the first two things the row states."""
        title_fields = [stated for stated in self.fields if _same_title(stated.text, title)]
        if not title_fields:
            # Most rows state another book: the author lines need not be read (#1341).
            return False
        author_fields = self._author_fields(authors)
        return any(
            self._opens_with(title_field, author_field)
            for title_field in title_fields
            for author_field in author_fields
            if not self.heading or self.heading in {title_field.text, author_field.text}
        )

    def _author_fields(self, authors: Sequence[str]) -> list[RowField]:
        """The author lines naming *authors*; an element around one adds translators to it, and nothing else."""
        naming = [stated for stated in self.fields if _names_authors(stated.text, authors)]
        return [
            line
            for line in naming
            if all(
                all(map(_states_nothing, self.texts[line.start : inner.start]))
                and _states_nothing(" ".join(self.texts[inner.end : line.end]))
                for inner in naming
                if line.holds(inner)
            )
        ]

    def _opens_with(self, one: RowField, other: RowField) -> bool:
        first, second = sorted((one, other), key=lambda stated: stated.start)
        return first.end <= second.start and all(
            map(_states_nothing, (*self.texts[: first.start], *self.texts[first.end : second.start]))
        )


# The matching below compares every entry with every row, so it normalizes the
# same few hundred texts and names over and over: one NBCC page took 1.45 s of
# CPU (#1341). The helpers are pure functions of their strings, so their
# results are kept; each returns an immutable value, so no caller can change a
# kept one. The bound is far above the texts of one page.
_CACHE_SIZE = 8192
# A row's fields include long annotations, and person_forms builds one
# rearrangement of the words per split point, quadratic in the length: kept,
# 32 annotations of one page held about 138 MiB after the page was done. Only
# calls whose strings add up to this many characters are kept, as in
# autoscout/identity.py; a longer call is computed each time. A short call can
# still give a long result: a 512-character text of two-letter words has 255
# rearrangements (94 KB), and one of 512 ligatures that NFKD spells out in 18
# letters each has 28 MB of them. So a result is kept only when its strings
# too add up to at most this many characters; a call with a longer one is
# computed each time. Measured over the shapes that keep the most (texts of
# four-byte characters, of one-letter names between commas), an entry keeps at
# most about 3 KB, and each helper's 8192 entries at most about 25 MiB.
_CACHED_LENGTH = 512
# Every kept helper's cache, so a test can look at what they hold.
_CACHES: list[Any] = []

_P = ParamSpec("_P")
_R = TypeVar("_R")


def _length(value: object) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, tuple):
        return sum(map(_length, value))
    return _CACHED_LENGTH + 1


def _result_length(value: object) -> int:
    """The characters of a helper's result, and one more for each part of a collection."""
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, str):
        return len(value)
    if isinstance(value, tuple | frozenset):
        return sum(_result_length(part) + 1 for part in value)
    return _CACHED_LENGTH + 1


class _LongResult(Exception):
    """Carries a result too long to keep out of the cache, which keeps nothing for a call that raises."""

    def __init__(self, result: Any) -> None:
        self.result = result


def _kept_when_short(function: Callable[_P, _R]) -> Callable[_P, _R]:
    """Keep *function*'s results for short calls with short results; compute the others each time, once."""

    @wraps(function)
    def short_result(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        result = function(*args, **kwargs)
        if _result_length(result) > _CACHED_LENGTH:
            raise _LongResult(result)
        return result

    cached = lru_cache(maxsize=_CACHE_SIZE)(short_result)
    _CACHES.append(cached)

    @wraps(function)
    def call(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        if not kwargs and _length(args) <= _CACHED_LENGTH:
            try:
                return cached(*args)
            except _LongResult as long:
                return cast(_R, long.result)
        return function(*args, **kwargs)

    return call


@_kept_when_short
def _person_forms(person: str) -> tuple[str, ...]:
    return tuple(person_forms(person))


@_kept_when_short
def _states_nothing(text: str) -> bool:
    """Whether a text between title and author is punctuation, a "by" or a translator credit."""
    return normalize_author_identity(text) in {"", "by"} or bool(_TRANSLATOR_CLAUSE.match(text.strip()))


@_kept_when_short
def _title_forms(text: str) -> tuple[str, str]:
    """A title as compared, whole and without its subtitle.

    Each kept result is two normalised forms of a text of at most
    ``_CACHED_LENGTH`` characters, so it grows with the text, not its square.
    """
    return normalize_author_identity(text), normalize_author_identity(normalize_work_title(text))


def _same_title(text: str, title: str) -> bool:
    """Equal titles, ignoring case, accents and punctuation; one side may leave out the subtitle.

    The forms are kept per text, not per pair: a page of a few hundred rows
    and entries makes more pairs than the cache holds (#1341).
    """
    stated, short_stated = _title_forms(text)
    wanted, short_wanted = _title_forms(title)
    if not stated or not wanted:
        return False
    return stated == wanted or (bool(short_stated) and (stated == short_wanted or wanted == short_stated))


@_kept_when_short
def _person_names(text: str) -> frozenset[str]:
    return frozenset(form for person in (text, *_PEOPLE_SEPARATOR.split(text)) for form in _person_forms(person))


def _names_authors(text: str, authors: Sequence[str]) -> bool:
    """Whether an element's text is an author line naming every one of *authors*.

    A translator the line names may be among them, but not alone.
    """
    return _names_author_tuple(text, tuple(authors))


@_kept_when_short
def _names_author_tuple(text: str, authors: tuple[str, ...]) -> bool:
    text = _BYLINE.sub("", text)
    clause = _TRANSLATOR_CLAUSE.search(text)
    writers = _person_names(text[: clause.start()] if clause else text)
    translators = _person_names(clause.group("translators").rstrip(" )")) if clause else frozenset()

    def named(author: str, people: frozenset[str]) -> bool:
        parts = [part for part in _PEOPLE_SEPARATOR.split(author) if part.strip()]
        return bool(people & set(_person_forms(author))) or (
            bool(parts) and all(people & set(_person_forms(part)) for part in parts)
        )

    wanted = [author for author in authors if author.strip()]
    return all(named(author, writers | translators) for author in wanted) and any(
        named(author, writers) for author in wanted
    )


@dataclass
class _Node:
    tag: str
    hidden: bool
    children: list[_Node | str] = field(default_factory=list)

    @property
    def elements(self) -> list[_Node]:
        return [child for child in self.children if isinstance(child, _Node)]

    def descendants(self) -> Iterator[_Node]:
        """Every element below this one, in page order."""
        for element in self.elements:
            yield element
            yield from element.descendants()

    def text(self, *, with_hidden: bool = False) -> str:
        return " ".join("".join(self._pieces(with_hidden)).split())

    def _pieces(self, with_hidden: bool) -> Iterator[str]:
        if self.hidden and not with_hidden:
            return
        for child in self.children:
            if isinstance(child, str):
                yield child
            else:
                yield from child._pieces(with_hidden)

    def read_into(self, texts: list[str]) -> list[RowField]:
        """Append each visible text here to *texts*, and return each element that sets text itself."""
        if self.hidden:
            return []
        start = len(texts)
        sets_text = False
        inner: list[RowField] = []
        for child in self.children:
            if isinstance(child, _Node):
                inner.extend(child.read_into(texts))
            elif child.strip():
                sets_text = True
                texts.append(child)
        return [RowField(self.text(), start, len(texts)), *inner] if sets_text else inner

    @property
    def level(self) -> int:
        return int(self.tag[1]) if self.tag in _HEADING_TAGS else 0

    def is_label(self) -> bool:
        """A paragraph whose whole text is set in one bold element, the heading of a page without headings."""
        bold = [element for element in self.descendants() if element.tag in {"b", "strong"}]
        return len(bold) == 1 and any(
            (text := self.text(with_hidden=hidden)) and bold[0].text(with_hidden=hidden) == text
            for hidden in (False, True)
        )


class _TreeBuilder(HTMLParser):
    """Read markup into elements, closing what HTML lets a page leave open."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("", False)
        self._open: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID_TAGS:
            if tag == "br":
                self._open[-1].children.append(" ")
            return
        self._close_implied(tag)
        if len(self._open) >= MAX_DEPTH:
            raise PageCategoryError(REASON_HEADING_MISSING, "the page nests its elements too deeply to be read")
        node = _Node(tag, _element_is_hidden(tag, attrs, parent_hidden=self._open[-1].hidden))
        self._open[-1].children.append(node)
        self._open.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        # HTML ignores the slash except in embedded drawings and formulas.
        if any(element.tag in {"svg", "math"} for element in self._open):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._open) - 1, 0, -1):
            if self._open[index].tag == tag:
                del self._open[index:]
                return

    def handle_data(self, data: str) -> None:
        self._open[-1].children.append(data)

    def _close_implied(self, tag: str) -> None:
        if tag in _CLOSES_PARAGRAPH:
            self._close_open({"p"}, until=_BLOCK_TAGS)
        if tag in _ROW_TAGS:
            self._close_open({tag}, until=_LIST_TAGS)
        if tag in {"td", "th"}:
            self._close_open({"td", "th"}, until=frozenset({"tr", "table"}))

    def _close_open(self, tags: set[str], *, until: frozenset[str]) -> None:
        for index in range(len(self._open) - 1, 0, -1):
            if self._open[index].tag in tags:
                del self._open[index:]
                return
            if self._open[index].tag in until:
                return


@dataclass(frozen=True)
class PageCategories:
    """The rows of one captured page, under its declared headings and under every other one of their level."""

    declared: tuple[str, ...]
    rows: tuple[PageRow, ...]
    other_rows: tuple[PageRow, ...]

    def lists_only_elsewhere(self, entry: Mapping[str, Any]) -> bool:
        """Whether the page states this book, and under undeclared categories alone."""
        title, authors = _identity(entry)
        return any(row.states(title, authors) for row in self.other_rows) and not any(
            row.states(title, authors) for row in self.rows
        )


def page_categories(html: str, source: Mapping[str, Any]) -> PageCategories | None:
    """Read the declared categories of a captured page, or ``None`` when the source declares none.

    Raises :class:`PageCategoryError` when a declared heading is not on the page.
    """
    headings = declared_headings(source)
    if not headings:
        return None
    return _page_categories(html, headings)


# Collecting one source reads its page by its categories several times: to
# filter the entries, to count the rows, to check the page's shape and to
# judge each dropped entry (#1341). The result is immutable and depends on
# the page and the headings alone. A page whose headings are missing raises,
# and is read again each time.
#
# What stays per page is the page's string, the key, and its rows: each
# visible text of a row once, and the text of each element of a row that sets
# text itself, so an element's text counts once more for each such element it
# sits in. On the NBCC page (16 KB) that is 82 KB, five times the page; but in
# a row of elements nested 195 deep, each with a word of its own, each word
# counts about a hundred times, and one 750 KB page of such rows keeps 37 to
# 75 MiB. So what each page keeps is weighed, and the last eight pages are
# kept within 16 MiB, least recent out first; a page heavier than that is read
# again each time. No helper's long call is kept (``_kept_when_short``).
_PAGE_CACHE_SIZE = 8
_PAGE_CACHE_BYTES = 16 * 2**20


@kept_within(_PAGE_CACHE_BYTES, _PAGE_CACHE_SIZE)
def _page_categories(html: str, headings: tuple[str, ...]) -> PageCategories:
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    declared = {normalize_visible_text(heading): heading for heading in headings}
    found = [node for node in builder.root.descendants() if node.level and not node.hidden]
    present = {normalize_visible_text(node.text()): node.level for node in found}
    missing = [heading for key, heading in declared.items() if key not in present]
    if missing:
        raise PageCategoryError(
            REASON_HEADING_MISSING,
            "declared category heading not found on the page: " + ", ".join(f"'{heading}'" for heading in missing),
        )
    levels = {node.level for node in found if normalize_visible_text(node.text()) in declared}
    rows: list[PageRow] = []
    other_rows: list[PageRow] = []
    for parent in (builder.root, *builder.root.descendants()):
        for index, child in enumerate(parent.children):
            if not isinstance(child, _Node) or child.hidden or child.level not in levels:
                continue
            category = declared.get(normalize_visible_text(child.text()))
            section = _section(parent.children[index + 1 :], child.level)
            found_rows, _level, _ended = _rows(section, category or child.text())
            (rows if category else other_rows).extend(found_rows)
    return PageCategories(headings, tuple(rows), tuple(other_rows))


def _section(following: Sequence[_Node | str], level: int) -> list[_Node | str]:
    """What stands beside a heading, up to the first element that is or holds a heading of its level or higher.

    A hidden heading ends the section too: what follows it is not known to
    belong to the category.
    """
    section: list[_Node | str] = []
    for node in following:
        if isinstance(node, _Node) and any(0 < part.level <= level for part in (node, *node.descendants())):
            break
        section.append(node)
    return section


def _rows(nodes: Sequence[_Node | str], category: str, level: int = 0) -> tuple[list[PageRow], int, bool]:
    """The rows of a section, the level of its last row heading, and whether the section ends here.

    *level* is the level of the last row heading before these nodes, 0 when
    there is none. What stands under that heading is the heading's, not the
    section's, whatever the heading is: a deeper heading ends the section, and
    a row without a heading of its own is not one of its rows.
    """
    rows: list[PageRow] = []
    heading = ""
    texts: list[str] = []
    fields: list[RowField] = []
    headed = False

    def close_row() -> bool:
        if len(fields) > 1:
            rows.append(PageRow(category, tuple(texts), tuple(fields), heading))
        return bool(heading) and len(fields) == 1

    for node in nodes:
        if isinstance(node, str):
            if node.strip():
                texts.append(node)
            continue
        inner = list(node.descendants())
        hides_heading = any(part.level and part.hidden for part in (node, *inner))
        hides_label = node.hidden and node.is_label() and len(fields) != 1
        if hides_label or (hides_heading and (node.hidden or headed)):
            close_row()
            return rows, level, True
        if node.hidden:
            continue
        holds_rows = any(part.tag in _ROW_TAGS for part in inner)
        inner_headings = [part for part in inner if part.level and not part.hidden]
        if node.level:
            close_row()
            if 0 < level < node.level:
                return rows, level, True
            heading, headed, level = node.text(), True, node.level
            texts = []
            node.read_into(texts)
            fields = [RowField(heading, 0, len(texts))]
        elif headed and (node.tag in _ROW_TAGS or holds_rows or inner_headings or hides_heading):
            if any(part.level > level for part in inner_headings):
                close_row()
                return rows, level, True
            node.read_into(texts)
        elif node.tag in _ROW_TAGS and not holds_rows and len(inner_headings) <= 1 and not hides_heading:
            row_level = inner_headings[0].level if inner_headings else 0
            if 0 < level < row_level:
                return rows, level, True
            if level and not row_level:
                continue
            level = row_level
            row_texts: list[str] = []
            if len(stated := node.read_into(row_texts)) > 1:
                row_heading = inner_headings[0].text() if inner_headings else ""
                rows.append(PageRow(category, tuple(row_texts), tuple(stated), row_heading))
            elif inner_headings:
                return rows, level, True
        elif node.tag in _ROW_TAGS or holds_rows or inner_headings or hides_heading:
            inner_rows, level, ended = _rows(node.children, category, level)
            rows.extend(inner_rows)
            if ended or hides_heading:
                return rows, level, True
        elif node.is_label() and len(fields) != 1:
            close_row()
            return rows, level, True
        elif heading:
            fields.extend(node.read_into(texts))
    return rows, level, close_row()


def page_shape_error(html: str, source: Mapping[str, Any]) -> str:
    """Return why the page cannot be read by its declared categories, or ``""``."""
    try:
        page_categories(html, source)
    except PageCategoryError as exc:
        return f"{exc.reason_code}: {exc}"
    return ""


def declared_row_count(html: str, source: Mapping[str, Any]) -> int | None:
    """How many rows the page holds under its declared headings, or ``None`` when that cannot be read."""
    try:
        page = page_categories(html, source)
    except PageCategoryError:
        return None
    return None if page is None else len(page.rows)


def filter_mentions(
    mentions: Sequence[dict[str, Any]], html: str, source: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    """Keep the mentions a row under a declared heading states, and give each its drop reason otherwise.

    A kept mention's ``candidate_category`` becomes the heading of its row.
    One row grounds one mention, and one mention takes one row: a book the
    page lists in two declared categories takes the one its own label names,
    else the first in page order. Every mention whose label is a category that
    grounds it takes a row of that category before any other choice is made,
    so a second entry of one book never takes the row of a well-labelled one.

    Raises :class:`PageCategoryError` when mentions were given and no declared
    heading grounds any of them.
    """
    page = page_categories(html, source)
    if page is None:
        return list(mentions), []
    matches: list[list[PageRow]] = []
    chosen: dict[int, PageRow] = {}
    reasons: dict[int, str] = {}
    taken: set[int] = set()
    named: list[list[PageRow]] = []
    for index, mention in enumerate(mentions):
        title, authors = _identity(mention)
        stated = [row for row in page.rows if row.states(title, authors)]
        matches.append(stated)
        label = normalize_visible_text(str(mention.get("candidate_category", "")))
        named.append([row for row in stated if normalize_visible_text(row.category) == label])
        if not stated:
            reasons[index] = DROP_OTHER_CATEGORY if page.lists_only_elsewhere(mention) else DROP_UNGROUNDED
    for candidates in (named, matches):
        for index, stated in enumerate(candidates):
            free = None if index in chosen else next((row for row in stated if id(row) not in taken), None)
            if free is not None:
                taken.add(id(free))
                chosen[index] = free
    for index, stated in enumerate(matches):
        if stated and index not in chosen:
            reasons[index] = DROP_DUPLICATE_ROW
    if mentions and not chosen:
        raise PageCategoryError(
            REASON_NO_GROUNDED_ENTRY,
            f"none of {len(mentions)} extracted entries stands under a declared category heading: "
            + ", ".join(f"'{heading}'" for heading in page.declared),
        )
    kept = [{**mentions[index], "candidate_category": chosen[index].category} for index in sorted(chosen)]
    return kept, [(mentions[index], reasons[index]) for index in sorted(reasons)]


def other_category_check(html: str, source: Mapping[str, Any]) -> Callable[[Any], bool]:
    """Return whether an extracted entry is a book of an undeclared category alone.

    It is the classification :func:`filter_mentions` drops such a book by, for
    the checks that count rows before or beside it. A source without declared
    categories, and a page they cannot be read from, have no such entry.
    """
    try:
        page = page_categories(html, source)
    except PageCategoryError:
        page = None
    if page is None:
        return lambda entry: False
    return lambda entry: isinstance(entry, Mapping) and page.lists_only_elsewhere(entry)


def _identity(mention: Mapping[str, Any]) -> tuple[str, list[str]]:
    authors = mention.get("primary_authors") or mention.get("authors") or []
    return str(mention.get("title", "")), [str(author) for author in authors] if isinstance(authors, list) else []


def carried_mentions_in_declared_categories(
    mentions: Sequence[dict[str, Any]], source: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """The mentions of a list collected earlier that its declared categories allow.

    Such a list has no page to check. One collected through the filter stores
    the page's own heading in every mention, so nothing is dropped; one
    collected before the source declared its categories loses the books of
    the others.
    """
    allowed = {normalize_visible_text(heading) for heading in declared_headings(source)}
    if not allowed:
        return list(mentions)
    return [
        mention for mention in mentions if normalize_visible_text(str(mention.get("candidate_category", ""))) in allowed
    ]


def deliberate_drop_count(dropped: Iterable[Mapping[str, str]]) -> int:
    """How many of a run's drops are the filter's own correct outcomes."""
    return sum(drop.get("reason") in DELIBERATE_DROPS for drop in dropped)


def debug_metadata(
    html: str, source: Mapping[str, Any], *, kept: int, dropped: Iterable[Mapping[str, str]]
) -> dict[str, Any]:
    """The run record of a filtered source: rows on the page, books kept, and drops per reason."""
    if ALLOWLIST_FIELD not in source:
        return {}
    reasons = Counter(str(drop.get("reason", "")) for drop in dropped)
    filtered = {
        reason: reasons[reason]
        for reason in (DROP_OTHER_CATEGORY, DROP_DUPLICATE_ROW, DROP_UNGROUNDED)
        if reasons[reason]
    }
    return {
        DEBUG_FIELD: {
            "page_row_count": declared_row_count(html, source),
            "kept_count": kept,
            "drop_counts": filtered,
            DELIBERATE_COUNT_FIELD: sum(filtered.get(reason, 0) for reason in DELIBERATE_DROPS),
        }
    }


def recorded_deliberate_drops(run_debug: object) -> int:
    """The deliberate drops a run record states; 0 for a run without the filter."""
    page = run_debug.get(DEBUG_FIELD) if isinstance(run_debug, Mapping) else None
    count = page.get(DELIBERATE_COUNT_FIELD) if isinstance(page, Mapping) else None
    return count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 0

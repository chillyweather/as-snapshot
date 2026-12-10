"""Per-book evidence links: one source's own page for one book (issue #1207).

One review page read on two days can name its author differently (the person
on one day, the publisher brand on the next). The title + author identity then
splits the book in two. A link a source gives to one book's own page is
evidence that two readings with the same title are that one book; a list,
roundup or chart page that shows many books is not.

A link is a ``(source_name, url)`` pair taken from a record's source evidence
(its ``evidence_url`` only: a ``source_url`` is the page the source was read
from, often a list). It is per-book for a record only when all of these hold:

- the URL is an http(s) URL that parses, is not a configured list URL of a
  source, and is carried by no other normalized title of that source among
  the records compared;
- the URL's path names the record's title, and names it as one book's page
  (see :func:`link_names_title`).

Two records share a per-book link only when they have the same normalized
title and do not carry two different identity ISBNs.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote
from urllib.parse import urljoin
from urllib.parse import urlsplit

from autoscout.identity import identity_isbn
from autoscout.identity import normalize_author_display
from autoscout.identity import normalized_contributor_set
from autoscout.identity import normalized_title
from autoscout.source_proposals import normalize_source_identity
from autoscout.source_proposals import page_identity

EvidenceLink = tuple[str, str]

# The signal probable-duplicates gives a same-title pair joined by a per-book link.
SAME_EVIDENCE_URL_SIGNAL = "same_evidence_url"

# The source config fields naming a page that lists many books.
_LIST_URL_FIELDS = ("url", "ranking_evidence_url")

# Fewer significant title words than this never name one book in a slug.
_MIN_TITLE_WORDS = 2

# A path segment listing many books: the segment right after it names the
# listing, not one book (``/topics/elon-musk``, ``/search/home-fires``), and so
# does the last segment of a path that starts with one
# (``/topics/books/elon-musk``); a page deeper under it can be one book's (Pan
# Macmillan's ``/authors/alexander-lee/the-first-ghetto/<isbn>``). Whole
# segments, any case.
_LISTING_SEGMENTS = frozenset(
    {
        "topics", "topic", "authors", "author", "tag", "tags", "tagged", "category", "categories",
        "search", "collections", "collection", "series", "genre", "genres", "lists", "list", "people",
        "person", "subjects", "subject", "keyword", "keywords", "themes", "theme", "profile", "section",
    }
)  # fmt: skip

# Words a per-book slug adds around the title that name no other book: the
# page kind and file extension, as the real slugs in Candidate History spell
# them (``-review``, ``-Audiobook``, ``-cover-reveal-exclusive``,
# ``article-12824-``, ``.html``, ``-by-ian-buruma``), and NuevosLibros'
# ``varios-autores`` for an anthology.
_PAGE_WORDS = frozenset(
    {
        "review", "book", "libro", "audiobook", "hoerbuch", "article", "cover", "reveal", "exclusive",
        "excerpt", "by", "html", "htm", "aspx", "php", "varios", "autores",
    }
)  # fmt: skip

# More words than this before the title are more than one publisher's name
# ("fondo de cultura economica", the longest in Candidate History).
_MAX_WORDS_BEFORE_TITLE = 3

# More words than this after the title name more than one book. Of the 1040
# links of Candidate History that qualified without this cap, 1018 add no word
# after the title once names, page words, digits and one-letter words are set
# aside and 9 add one (``kate`` for "Katie Clapham"). The 13 that add two to
# eight spell a full subtitle (audiobooks.com), an edition or a news story, or
# are the Lonely Planet reading of Patrick Kinsella's review, which qualifies
# beside the Kinsella reading; roundups add two or more
# (``elon-musk-biography-roundup``).
_MAX_WORDS_AFTER_TITLE = 1

_YEAR = re.compile(r"(?:19|20)\d\d")

# Words a slug may drop or keep between the title's words. They never count
# as significant: "Don't Hike Naked in Switzerland" is named by
# ``dont-hike-naked-switzerland``. English, Spanish, French and German, the
# languages of the configured sources.
_STOP_WORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "of", "in", "on", "at", "to", "for", "by", "with", "from",
        "el", "la", "los", "las", "lo", "un", "una", "y", "e", "o", "de", "del", "en", "al",
        "le", "les", "des", "du", "et", "der", "die", "das", "und", "von", "im", "zu",
    }
)  # fmt: skip

_APOSTROPHES = re.compile(r"['’‘`ʼ´]")
_WORD = re.compile(r"[^\W_]+")


def slug_words(text: str) -> list[str]:
    """The words of a title, a name or a URL path segment, compared as a slug spells them.

    This is the title's identity normalization (lowercase, every non-word
    character a separator) with two slug conventions added: diacritics are
    dropped (``Café`` is ``cafe``) and an apostrophe joins its word instead
    of splitting it (``Don't``, with a straight or curly apostrophe, is ``dont``).
    """
    folded = "".join(
        character for character in unicodedata.normalize("NFKD", text) if not unicodedata.combining(character)
    )
    return _WORD.findall(_APOSTROPHES.sub("", folded.casefold()))


def _title_words(title: str) -> list[str]:
    """The significant words of a work title: no subtitle, no stop words."""
    work_title = re.split(r"[:：]", title, maxsplit=1)[0]
    return [word for word in slug_words(work_title) if word not in _STOP_WORDS]


def _title_span(segment: Sequence[str], title: Sequence[str]) -> tuple[int, int] | None:
    """The ``[start, end)`` of the first run of *segment* that spells *title*.

    The title's words must follow each other; only stop words may stand
    between them.
    """
    for start, word in enumerate(segment):
        if word != title[0]:
            continue
        matched, index = 1, start + 1
        while matched < len(title) and index < len(segment):
            if segment[index] == title[matched]:
                matched += 1
            elif segment[index] not in _STOP_WORDS:
                break
            index += 1
        if matched == len(title):
            return start, index
    return None


def _split_url(url: str) -> Any:
    """The parts of *url*, or None when it does not parse (``https://[bad``)."""
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _path_segments(url: str) -> list[list[str]]:
    """The words of each path segment of *url*, except one that names a listing."""
    parts = _split_url(url)
    raw = [unquote(segment) for segment in parts.path.split("/") if segment] if parts else []
    listed = bool(raw) and raw[0].casefold() in _LISTING_SEGMENTS
    return [
        slug_words(segment)
        for index, segment in enumerate(raw)
        if (index == 0 or raw[index - 1].casefold() not in _LISTING_SEGMENTS) and not (listed and index == len(raw) - 1)
    ]


@dataclass(frozen=True)
class _TitleSlug:
    """One path segment that spells a title: the words before and after it."""

    before: tuple[str, ...]
    after: tuple[str, ...]

    def names(self, name: Sequence[str]) -> bool:
        return _contains_run(self.before, name) or _contains_run(self.after, name)


def _title_slugs(url: str, title: str) -> list[_TitleSlug]:
    """Each path segment of *url* that spells *title*, split around the title's words."""
    words = _title_words(title)
    if len(words) < _MIN_TITLE_WORDS:
        return []
    slugs = []
    for segment in _path_segments(url):
        span = _title_span(segment, words)
        if span is not None:
            slugs.append(_TitleSlug(tuple(segment[: span[0]]), tuple(segment[span[1] :])))
    return slugs


def _names_one_book(slug: _TitleSlug, title: str, names: Sequence[Sequence[str]]) -> bool:
    """True when the segment adds nothing to the title that names other books.

    The words of the names (authors and publishers, in any order: Booklist
    spells ``macfarlane-robert``), page words, digits, one-letter words
    (``writer-s``, an initial), stop words and the title's own words (its
    subtitle) aside, the segment may add at most one
    word after the title, and no year right after it. Unless it spells one of
    the names, it may also add words on one side of the title only, and at
    most a publisher's name before it. ``two-books-called-the-good-life-reviewed``,
    ``best-books-of-2026-so-far``, ``elon-musk-biography-roundup`` and a
    roundup slug that strings several titles after the first name many books.
    """
    own, named_words = set(slug_words(title)), {word for name in names for word in name}

    def extra(word: str) -> bool:
        return (
            len(word) > 1
            and word not in _STOP_WORDS
            and word not in _PAGE_WORDS
            and word not in named_words
            and not any(c.isdigit() for c in word)
        )

    before = [word for word in slug.before if extra(word)]
    after = [word for word in slug.after if extra(word) and word not in own]
    following = [word for word in slug.after if word not in _STOP_WORDS][:1]
    dated = bool(following) and _YEAR.fullmatch(following[0]) is not None and following[0] not in own
    if dated or len(after) > _MAX_WORDS_AFTER_TITLE:
        return False
    named = any(slug.names(name) for name in names)
    return named or (not (before and after) and len(before) <= _MAX_WORDS_BEFORE_TITLE)


def _reading_names(authors: Iterable[Any], publisher: Any = "") -> list[list[str]]:
    names = [slug_words(normalize_author_display(str(author))) for author in authors]
    names.append(slug_words(str(publisher or "")))
    return [name for name in names if name]


def link_names_title(url: str, title: str, authors: Iterable[Any] = (), publisher: Any = "") -> bool:
    """True when one path segment of *url* names *title* as one book's page.

    The title's significant words (subtitle and stop words dropped, see
    :func:`slug_words`) must appear in that segment in order and contiguous,
    stop words aside, and there must be at least two of them: a one-word
    title never names one book. The query and fragment name nothing, and
    neither does the segment right after a listing segment (``/topics/``,
    ``/search/``) nor the last segment of a path that starts with one.
    The segment must not name more books than this one (see
    :func:`_names_one_book`); *authors* and *publisher* are the reading's.
    """
    names = _reading_names(authors, publisher)
    return any(_names_one_book(slug, title, names) for slug in _title_slugs(url, title))


def _normalized_url(value: Any, base: str = "") -> str:
    """The normalized http(s) URL, or "" when there is none or it does not parse."""
    url = str(value or "").strip()
    parts = _split_url(url) if url else None
    if parts is None:
        return ""
    try:
        if not parts.scheme and base:
            url = urljoin(base, url)
        if urlsplit(url).scheme.casefold() not in {"http", "https"}:
            return ""
        return normalize_source_identity(url)
    except ValueError:
        return ""


def _evidence_entries(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """A record's source evidence, or the record itself when it is one source mention."""
    evidence = record.get("source_evidence")
    if isinstance(evidence, list):
        return [entry for entry in evidence if isinstance(entry, Mapping)]
    return [record]


def _entry_links(entry: Mapping[str, Any]) -> frozenset[EvidenceLink]:
    source = str(entry.get("source_name", "") or "").strip()
    if not source:
        return frozenset()
    url = _normalized_url(entry.get("evidence_url"), str(entry.get("source_url", "") or "").strip())
    return frozenset({(source, url)} if url else ())


def evidence_links(record: Mapping[str, Any]) -> frozenset[EvidenceLink]:
    """Every nonblank ``(source_name, normalized evidence url)`` of a record, per-book or not."""
    links: set[EvidenceLink] = set()
    for entry in _evidence_entries(record):
        links |= _entry_links(entry)
    return frozenset(links)


def source_list_urls(sources: Iterable[Any]) -> frozenset[str]:
    """The normalized list URLs of the configured sources."""
    urls = {
        _normalized_url(source.get(field))
        for source in sources
        if isinstance(source, Mapping)
        for field in _LIST_URL_FIELDS
    }
    return frozenset(url for url in urls if url)


def configured_list_pages(sources: Iterable[Any]) -> tuple[str, ...]:
    """The configured sources' list URLs as configured, query kept (#1204); :func:`source_list_urls` drops it."""
    urls = (
        str(source.get(field) or "").strip()
        for source in sources
        if isinstance(source, Mapping)
        for field in _LIST_URL_FIELDS
    )
    return tuple(url for url in urls if url)


def _isbns_conflict(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    first_isbn, second_isbn = identity_isbn(dict(first)), identity_isbn(dict(second))
    return bool(first_isbn and second_isbn and first_isbn != second_isbn)


@dataclass(frozen=True)
class PerBookLinks:
    """Which evidence links of a set of records are per-book."""

    excluded: frozenset[EvidenceLink]
    list_urls: frozenset[str] = frozenset()

    @classmethod
    def of(cls, records: Iterable[Any], list_urls: Iterable[str] = ()) -> PerBookLinks:
        """Exclude each link more than one normalized title carries, and every list URL."""
        titles_by_link: dict[EvidenceLink, set[str]] = {}
        for record in records:
            if not isinstance(record, Mapping):
                continue
            title = normalized_title(dict(record))
            for link in evidence_links(record):
                titles_by_link.setdefault(link, set()).add(title)
        shared = frozenset(link for link, titles in titles_by_link.items() if len(titles) > 1)
        return cls(shared, frozenset(url for url in (_normalized_url(item) for item in list_urls) if url))

    def links(self, record: Mapping[str, Any], other: Mapping[str, Any] | None = None) -> frozenset[EvidenceLink]:
        """The record's per-book links: those whose path names its title as one book's page.

        The names a slug may spell are the record's, and *other*'s when the
        record is compared with another reading of it.
        """
        title = str(record.get("title", "") or "")
        names = [
            name
            for reading in (record, other or {})
            for name in _reading_names(reading.get("primary_authors") or [], reading.get("publisher", ""))
        ]
        return frozenset(
            link
            for link in evidence_links(record)
            if link not in self.excluded
            and link[1] not in self.list_urls
            and any(_names_one_book(slug, title, names) for slug in _title_slugs(link[1], title))
        )

    def shared(self, first: Mapping[str, Any], second: Mapping[str, Any]) -> frozenset[EvidenceLink]:
        """The per-book links two records of one book share; empty otherwise.

        Empty unless both have the same normalized title and they do not carry
        two different identity ISBNs.
        """
        title = normalized_title(dict(first))
        if not title or title != normalized_title(dict(second)) or _isbns_conflict(first, second):
            return frozenset()
        return self.links(first, second) & self.links(second, first)


def authors_disagree(first: Mapping[str, Any], second: Mapping[str, Any]) -> bool:
    """True when both records name authors and share none of them."""
    first_people = normalized_contributor_set(dict(first))
    second_people = normalized_contributor_set(dict(second))
    return bool(first_people and second_people and not first_people & second_people)


def _contains_run(words: Sequence[str], run: Sequence[str]) -> bool:
    size = len(run)
    return size > 0 and any(list(words[index : index + size]) == list(run) for index in range(len(words) - size + 1))


def _position_after_title(author: Any, slugs: Sequence[_TitleSlug]) -> int | None:
    """Where a title slug first spells *author* in full after the title, or None."""
    name = slug_words(normalize_author_display(str(author)))
    positions = [
        index
        for slug in slugs
        for index in range(len(slug.after) - len(name) + 1)
        if name and list(slug.after[index : index + len(name)]) == name
    ]
    return min(positions, default=None)


def _named_after_title(reading: Mapping[str, Any], slugs: Sequence[_TitleSlug]) -> bool:
    """True when a title slug spells one of the reading's authors in full after the title.

    ``<title>-<author>`` names the author; a name before the title
    (NuevosLibros' ``<publisher>-<title>``) is no evidence of authorship.
    """
    return any(_position_after_title(author, slugs) is not None for author in reading.get("primary_authors") or [])


def _authors_in_slug_order(readings: Sequence[Mapping[str, Any]], slugs: Sequence[_TitleSlug]) -> list[Any]:
    """Every author of *readings* once, in the order the slug names them after the title."""
    authors: dict[str, Any] = {}
    for reading in readings:
        for author in reading.get("primary_authors") or []:
            authors.setdefault(normalize_author_display(str(author)).casefold(), author)

    def order(author: Any) -> tuple[bool, int]:
        position = _position_after_title(author, slugs)
        return position is None, position or 0

    return sorted(authors.values(), key=order)


def _is_publisher(reading: Mapping[str, Any], publishers: Sequence[Sequence[str]]) -> bool:
    """True when every author of the reading is a publisher's brand.

    A brand is the start of the publisher's name, or all of it: "Lonely
    Planet" is the brand of "Lonely Planet Global Limited".
    """
    authors = [slug_words(str(author)) for author in reading.get("primary_authors") or []]
    return bool(authors) and all(
        author and any(list(publisher[: len(author)]) == author for publisher in publishers) for author in authors
    )


def preferred_reading(readings: Sequence[Mapping[str, Any]], links: Iterable[EvidenceLink]) -> Mapping[str, Any]:
    """The author reading to keep when a per-book link joins readings that disagree.

    *readings* starts with the default (the stored record), which changes
    only on positive evidence. A reading whose author is the publisher's
    brand never wins over one that is not, whatever the URL says, unless the
    per-book URL names it after the title's words ("Patrick Kinsella" of
    "Patrick Kinsella Books" on ``<title>-patrick-kinsella-review``). When
    the URL names every reading after the title, they are co-authors read on
    different days: the default with all their authors, in the slug's order,
    is kept. Else the reading the URL names after the title wins. Otherwise
    the default stays.
    """
    title = str(readings[0].get("title", "") or "")
    slugs = [slug for _source, url in links for slug in _title_slugs(url, title)]
    publishers = [
        words for words in (slug_words(str(reading.get("publisher", "") or "")) for reading in readings) if words
    ]
    kept = [
        reading for reading in readings if not _is_publisher(reading, publishers) or _named_after_title(reading, slugs)
    ]
    if kept and len(kept) < len(readings):
        return kept[0]
    named = [reading for reading in readings if _named_after_title(reading, slugs)]
    if len(named) == len(readings) > 1:
        return {**readings[0], "primary_authors": _authors_in_slug_order(readings, slugs)}
    return named[0] if named else readings[0]


OTHER_READING_NOTE = "Другое прочтение автора на этой странице: {authors}."


def note_other_reading(evidence: Iterable[Any], links: Iterable[EvidenceLink], authors: Sequence[Any]) -> None:
    """Keep an author reading that was not kept in the evidence entries of the joining links."""
    names = ", ".join(str(author).strip() for author in authors if str(author).strip())
    if not names:
        return
    sentence = OTHER_READING_NOTE.format(authors=names)
    wanted = set(links)
    for entry in evidence:
        if not isinstance(entry, dict) or not _entry_links(entry) & wanted:
            continue
        note = str(entry.get("evidence_note", "") or "").strip()
        if sentence not in note:
            entry["evidence_note"] = f"{note} {sentence}".strip()


# What the card's source line links (#1204): the book's own page on the
# source, or the list the source was read from.
BOOK_PAGE = "book_page"
LIST_PAGE = "list_page"
# The review row fields that carry a :class:`SourceLink`; ``source_url`` stays the page the source was read from.
SOURCE_LINK_URL_FIELD = "source_link_url"
SOURCE_LINK_KIND_FIELD = "source_link_kind"

_PM_HOST = "publishersmarketplace.com"

# A page as two URLs naming it compare: the URL without its scheme, and its query.
_PageKey = tuple[str, str]

# A data file is never a book's page, whatever the number of titles naming it.
_DATA_FILE_SUFFIXES = (".csv", ".json", ".xml")


def is_pm_dealmaker_url(url: Any) -> bool:
    """True for a Publishers Marketplace dealmaker page (``/dealmakers/...``): an agent's member page, not a book's."""
    parts = _split_url(str(url or "").strip())
    if parts is None:
        return False
    host = (parts.hostname or "").casefold()
    if host.startswith("www."):
        host = host[4:]
    return host == _PM_HOST and parts.path.casefold().startswith("/dealmakers/")


@dataclass(frozen=True)
class SourceLink:
    """The link of the card's source line and what it opens.

    ``kind`` is :data:`BOOK_PAGE`, :data:`LIST_PAGE`, or "" when the line
    keeps the source's URL without saying what it is (a Publishers
    Marketplace dealmaker page, a URL not known to show many books, or no
    http(s) URL to link).
    """

    url: str
    kind: str


def _page_key(url: str) -> _PageKey | None:
    """The page *url* names: scheme, host case, ``www.`` and a trailing slash aside, query included."""
    try:
        identity, query = page_identity(url)
    except ValueError:
        return None
    return identity.split("://", 1)[-1], query


def _is_web_url(url: str) -> bool:
    return url.casefold().startswith(("http://", "https://"))


def _is_data_file(url: str) -> bool:
    """True when *url*'s path ends in a data-file extension (``.csv``, ``.json``, ``.xml``)."""
    parts = _split_url(url)
    return parts is not None and parts.path.casefold().endswith(_DATA_FILE_SUFFIXES)


def _resolved(url: str, *bases: str) -> str:
    """*url* made absolute against the first http(s) base, or *url* as it is."""
    if _is_web_url(url):
        return url
    for base in bases:
        if _is_web_url(base):
            try:
                return urljoin(base, url)
            except ValueError:
                return url
    return url


def _signal_entries(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The record's primary signal, then its source evidence: a list, or one object as an old record stores it."""
    primary = record.get("primary_signal")
    entries = [primary] if isinstance(primary, Mapping) else []
    evidence = record.get("source_evidence")
    if isinstance(evidence, Mapping):
        entries.append(evidence)
    elif isinstance(evidence, list):
        entries.extend(entry for entry in evidence if isinstance(entry, Mapping))
    return entries


def _counted_entries(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The entries a record names pages with: its signal entries, and an exclusion record's ``evidence``."""
    entries = _signal_entries(record)
    evidence = record.get("evidence")
    if isinstance(evidence, list):
        entries.extend(entry for entry in evidence if isinstance(entry, Mapping))
    return entries


def _entry_pages(entry: Mapping[str, Any]) -> list[str]:
    """The http(s) pages an entry names: its ``evidence_url``, made absolute against its ``source_url``, and that."""
    source_url = str(entry.get("source_url", "") or "").strip()
    evidence = str(entry.get("evidence_url", "") or "").strip()
    pages = [_resolved(evidence, source_url) if evidence else "", source_url]
    return [page for page in pages if _is_web_url(page)]


# One book as a page names it: its normalized title's words and the record (for its authors).
_Reading = tuple[tuple[str, ...], Mapping[str, Any]]


def _one_book(first: _Reading, second: _Reading) -> bool:
    """True when two readings of one page are one book.

    Their normalized titles are equal, whoever the authors, or one is a
    whole-word prefix of the other (a short title and the title with its
    subtitle) and the authors do not disagree.
    """
    (first_words, first_record), (second_words, second_record) = first, second
    if first_words == second_words:
        return True
    shorter, longer = sorted((first_words, second_words), key=len)
    return longer[: len(shorter)] == shorter and not authors_disagree(first_record, second_record)


def _shows_many_books(readings: Sequence[_Reading]) -> bool:
    return any(not _one_book(first, second) for index, first in enumerate(readings) for second in readings[:index])


@dataclass(frozen=True)
class ManyBookPages:
    """The pages that show many books, so a source line linking one links a list.

    A page shows many books when entries of one source carry it (as
    ``evidence_url`` or ``source_url``) for two readings that are not one
    book (:func:`_one_book`) among the records given (an exclusion record's
    ``evidence`` entries counted too), or when it is a configured list URL of
    a source. Equal ``source_url`` and ``evidence_url`` alone say nothing:
    one review page can be both.
    """

    by_source: frozenset[tuple[str, _PageKey]] = frozenset()
    list_pages: frozenset[_PageKey] = frozenset()

    @classmethod
    def of(cls, records: Iterable[Any], list_urls: Iterable[str] = ()) -> ManyBookPages:
        """Compute the pages once over every record the review has, not only the rows it shows."""
        readings_by_page: dict[tuple[str, _PageKey], dict[tuple[str, ...], _Reading]] = {}
        for record in records:
            if not isinstance(record, Mapping):
                continue
            words = tuple(normalized_title(dict(record)).split())
            if not words:
                continue
            for entry in _counted_entries(record):
                source = str(entry.get("source_name", "") or "").strip()
                if not source:
                    continue
                for page in _entry_pages(entry):
                    key = _page_key(page)
                    if key is not None:
                        readings_by_page.setdefault((source, key), {}).setdefault(words, (words, record))
        shared = frozenset(
            page for page, readings in readings_by_page.items() if _shows_many_books(list(readings.values()))
        )
        configured = {_page_key(url) for url in (str(item or "").strip() for item in list_urls) if _is_web_url(url)}
        return cls(shared, frozenset(key for key in configured if key is not None))

    def has(self, source_name: str, url: str) -> bool:
        """True when *url*, read from *source_name*, shows many books."""
        key = _page_key(url)
        return key is not None and (key in self.list_pages or (source_name.strip(), key) in self.by_source)


# No page known to show many books: a row built outside a review marks no list.
NO_MANY_BOOK_PAGES = ManyBookPages()


def source_line_link(
    source_name: Any, source_url: Any, record: Mapping[str, Any], many_book_pages: ManyBookPages
) -> SourceLink:
    """The link of the card's source line for the shown source (*source_name*, read from *source_url*).

    Among the record's entries of that source (the primary signal first),
    the first ``evidence_url``, made absolute against the entry's or the
    shown source URL, that is an http(s) URL, not a data file (``.csv``,
    ``.json``, ``.xml``), not a Publishers Marketplace dealmaker page and
    not one of *many_book_pages* is the book's page; it
    may equal the source URL (a single review read from its own page).
    Without one, a dealmaker page keeps *source_url*, unmarked; otherwise
    the line links *source_url*, the list when it is one of
    *many_book_pages* and unmarked when it is not known to be one.
    """
    list_url = str(source_url or "").strip()
    name = str(source_name or "").strip()
    entries = [entry for entry in _signal_entries(record) if name and str(entry.get("source_name", "")).strip() == name]
    dealmaker = False
    for entry in entries:
        evidence = str(entry.get("evidence_url", "") or "").strip()
        if not evidence:
            continue
        page = _resolved(evidence, str(entry.get("source_url", "") or "").strip(), list_url)
        if not _is_web_url(page) or _is_data_file(page):
            continue
        if is_pm_dealmaker_url(page):
            dealmaker = True
        elif not many_book_pages.has(name, page):
            return SourceLink(page, BOOK_PAGE)
    if not dealmaker and _is_web_url(list_url) and many_book_pages.has(name, list_url):
        return SourceLink(list_url, LIST_PAGE)
    return SourceLink(list_url, "")


def row_source_link(row: Mapping[str, Any]) -> SourceLink:
    """The :class:`SourceLink` a review row carries; a row built without one links its ``source_url``, unmarked."""
    if SOURCE_LINK_URL_FIELD not in row:
        return SourceLink(str(row.get("source_url", "") or "").strip(), "")
    return SourceLink(str(row.get(SOURCE_LINK_URL_FIELD) or "").strip(), str(row.get(SOURCE_LINK_KIND_FIELD) or ""))

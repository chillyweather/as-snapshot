"""Work identity normalization — single authoritative implementation.

One place to decide what constitutes the «same» work when comparing
titles and author names across sources.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from functools import lru_cache
from typing import Any
from typing import TypeVar
from typing import cast

# One author value can name several people. A source that prints its whole
# author cell joins them with a spaced slash: Bokhandlerforeningen prints
# ``Hevrøy, Hans Ola / Ngan, John`` (issue #756). Only a slash with whitespace
# on both sides separates people, so ``AC/DC`` and ``Hans/Ola`` stay one name.
AUTHOR_LIST_SLASH = re.compile(r"\s/\s")
# Identity matching also separates people at a literal ``&``, the join used by
# merged Candidate History displays.
AUTHOR_LIST_SEPARATOR = re.compile(r"&|\s/\s")


def split_author_list(value: object) -> list[str]:
    """Return the people a spaced-slash author value names, each as printed.

    A value without a spaced slash is returned as one entry, unchanged apart
    from surrounding whitespace. Name order and spelling are not rewritten.
    """
    text = str(value or "")
    if not AUTHOR_LIST_SLASH.search(text):
        return [text.strip()] if text.strip() else []
    return [part.strip() for part in AUTHOR_LIST_SLASH.split(text) if part.strip()]


def stored_author_list(value: object) -> list[str]:
    """Return a stored ``primary_authors`` value as a list of non-blank names.

    Old records may hold one string, ``null`` or another shape: a string is
    one author, a list keeps its non-blank items as strings, anything else
    names nobody.
    """
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [str(author) for author in value if str(author).strip()]
    return []


# Identity comparison normalizes the same short titles and names millions of
# times in one run (#1341), so the normalizers below keep their results for
# short strings. They are pure functions of an immutable ``str`` and return a
# ``str`` (or a set of them). Longer texts, such as the whole text of a
# captured page, are normalized without the cache so that they cannot evict
# the names and titles that repeat. A result is kept only when it is short
# too, as NFKD spells some characters out in 18 letters: up to 512
# characters, each part of a set counting 32 more, about what a string object
# and its slot take beside its characters. So the longest entry is a key and
# a result of 512 four-byte characters, about 4 KB; measured over that shape,
# ligatures and sets of one-letter names, the five caches keep at most 34, 34,
# 34, 17 and 17 MiB at their 8192 entries, 136 MiB together. The suite's 4.1
# million identity lookups find 99.99 per cent of the hits that 65536 entries
# found, and keys up to 256 characters would cost the files that use these
# caches most measurable time (#1341).
_CACHE_SIZE = 8192
_CACHED_LENGTH = 512
_PART_LENGTH = 32

_NON_WORD_RUN = re.compile(r"[^\w]+")
_SUBTITLE_COLON = re.compile(r"[:：]")
_NON_ASCII_RUN = re.compile(r"[^\x00-\x7f]+")


def _cacheable(value: str) -> bool:
    return type(value) is str and len(value) <= _CACHED_LENGTH


class _LongResult(Exception):
    """Carries a result too long to keep out of a cache, which keeps nothing for a call that raises."""

    def __init__(self, result: Any) -> None:
        self.result = result


_R = TypeVar("_R", str, frozenset[str])


def _kept_when_short(function: Callable[[str], _R]) -> Callable[[str], _R]:
    """Keep *function*'s results that are short too; raise a long one in a ``_LongResult``, keeping nothing."""

    def short_result(value: str) -> _R:
        result = function(value)
        length = len(result) if isinstance(result, str) else sum(len(part) + _PART_LENGTH for part in result)
        if length > _CACHED_LENGTH:
            raise _LongResult(result)
        return result

    return lru_cache(maxsize=_CACHE_SIZE)(short_result)


def _identity_text(value: str) -> str:
    return _NON_WORD_RUN.sub(" ", value.lower()).strip()


_cached_identity_text = _kept_when_short(_identity_text)


def normalize_identity_text(value: str) -> str:
    """Collapse all non-word characters to spaces, lowercase, and strip.

    Used to compare titles and author names for identity matching,
    e.g. in Russian-edition checks and in work-identity deduplication.
    """
    if _cacheable(value):
        try:
            return _cached_identity_text(value)
        except _LongResult as long:
            return cast(str, long.result)
    return _identity_text(value)


def _without_accents(run: re.Match[str]) -> str:
    return "".join(
        character for character in unicodedata.normalize("NFKD", run.group()) if not unicodedata.combining(character)
    )


def _accent_free(value: str) -> str:
    """Decompose *value* (NFKD) and drop its combining marks.

    An ASCII character is a starter that NFKD leaves unchanged, and canonical
    reordering never moves a mark across a starter, so decomposing each run
    of non-ASCII characters on its own gives the same text as decomposing the
    whole string, and pure ASCII needs no work at all.
    """
    if value.isascii():
        return value
    return _NON_ASCII_RUN.sub(_without_accents, value)


def _author_identity(value: str) -> str:
    return normalize_identity_text(_accent_free(value))


_cached_author_identity = _kept_when_short(_author_identity)


def normalize_author_identity(value: str) -> str:
    """Normalize an author name for identity matching, ignoring accents."""
    if _cacheable(value):
        try:
            return _cached_author_identity(value)
        except _LongResult as long:
            return cast(str, long.result)
    return _author_identity(value)


def _work_title(value: str) -> str:
    return normalize_identity_text(_SUBTITLE_COLON.split(value, maxsplit=1)[0])


_cached_work_title = _kept_when_short(_work_title)


def normalize_work_title(value: str) -> str:
    """Normalize a title at work level, ignoring a colon-delimited subtitle.

    ASCII and fullwidth colons are equivalent subtitle delimiters.
    Sources commonly publish either the short title or ``Title: Subtitle``.
    The subtitle is presentation metadata and must not split mentions of the
    same work when the primary authors also match.
    """
    if _cacheable(value):
        try:
            return _cached_work_title(value)
        except _LongResult as long:
            return cast(str, long.result)
    return _work_title(value)


_HONORIFIC_PREFIX = re.compile(
    r"^(?:(?:prof|mme|mlle|dr|pr)\.?(?:\s+|,\s*)|m(?:\.|,\s+))+",
    flags=re.IGNORECASE,
)
_CREDENTIAL_SUFFIX = re.compile(
    r"(?:[\s,;]+(?:m\.?\s*d|p\.?\s*h\.?\s*d|jr|sr)\.?\s*)+$",
    flags=re.IGNORECASE,
)

# This is an explicit allowlist, not a structural period/token stripper.
# Exact supported wrappers are ``Dr. med.``, ``Dr med.``, ``Dr. med``,
# ``Dr med``, ``Dr.med.``, and ``Dr.med``.
_GERMAN_MEDICAL_CREDENTIAL_PREFIXES = (
    "dr. med. ",
    "dr med. ",
    "dr. med ",
    "dr med ",
    "dr.med. ",
    "dr.med ",
)


def _strip_german_medical_credential_prefix(value: str) -> str:
    """Strip only allowlisted ``Dr. med.`` punctuation wrappers.

    Unknown short leading tokens such as ``X. Y.`` are intentionally left
    intact; adding a general period or token stripper would create false
    identity merges.
    """
    lowered = value.casefold()
    for prefix in _GERMAN_MEDICAL_CREDENTIAL_PREFIXES:
        if lowered.startswith(prefix):
            return value[len(prefix) :].lstrip()
    return value


def _strip_author_wrappers_once(value: str) -> str:
    """Strip allowlisted wrappers and trailing commas or semicolons once."""
    value = value.strip().rstrip(",; ").strip()
    value = _strip_german_medical_credential_prefix(value)
    value = _HONORIFIC_PREFIX.sub("", value).strip()
    while value:
        stripped = _CREDENTIAL_SUFFIX.sub("", value).strip().rstrip(",; ").strip()
        if stripped == value:
            break
        value = stripped
    return value


def _strip_author_wrappers(value: str) -> str:
    """Strip wrappers and collapse whitespace until nothing changes.

    One stripping step can expose another wrapper (``Dr.med. Prof. Dr.med.
    X``), and collapsing whitespace can make a supported prefix out of one
    with a tab in it, so the step repeats to a fixed point, collapsing
    whitespace before each recheck. That keeps the result stable under a
    second pass and the same for names that differ only in whitespace.
    """
    value = " ".join(value.split())
    while True:
        # Collapse before every recheck: ``Dr.<tab>med.`` must read as the
        # ``Dr. med.`` credential, not as ``Dr.`` followed by ``med.``.
        stripped = " ".join(_strip_author_wrappers_once(value).split())
        if stripped == value:
            return value
        value = stripped


def _author_display(value: object) -> str:
    value = _strip_author_wrappers_once(str(value or ""))
    surname, comma, given = value.partition(",")
    if not comma or not surname.strip() or not given.strip():
        # The second single pass is the one the name always had; the fixed
        # point only finishes what it leaves.
        return _strip_author_wrappers(_strip_author_wrappers_once(value))
    # A wrapper can occur in the second part of a surname-first display, and
    # a comma-bearing suffix (``, Jr.``) there is stripped before the
    # remaining commas become spaces.
    swapped = _strip_author_wrappers_once(f"{given.strip()} {surname.strip()}")
    if swapped.startswith(","):
        # Stripping a wrapper left the name starting with a comma
        # (``Smith, M., III`` -> ``, III Smith``). A second pass does not swap
        # such a name, so its commas stay and nothing after it is stripped.
        return _strip_author_wrappers(swapped)
    return _strip_author_wrappers(swapped.replace(",", " "))


_cached_author_display = _kept_when_short(_author_display)


def normalize_author_display(value: str) -> str:
    """Normalize an author name for identity comparison without rewriting facts.

    Maps the conservative ``Last, First`` display form to ``First Last``: when
    the name, after wrapper stripping, has text on both sides of its first
    comma, the two sides are swapped around that comma. Any comma left after
    the swap becomes a space, so ``Ford, Henry, III`` gives ``Henry III Ford``
    and ``Rowling, J. K., 1965-`` gives ``J. K. 1965- Rowling``; the surname
    stays the last word, and identity text is the same as before issue #1215.
    Life dates and role words are not stripped. A name whose first comma has
    no text on one side keeps its commas, and so does a swapped name that
    starts with a comma once a wrapper is stripped (``Smith, M., III`` gives
    ``, III Smith``).

    It removes only allowlisted presentation wrappers: leading ``M.``, ``Mme``,
    ``Mlle``, ``Dr.``, ``Pr.``, ``Prof.``, and the German ``Dr. med.``
    punctuation variants (``Dr. med.``, ``Dr med.``, ``Dr. med``, ``Dr med``,
    ``Dr.med.``, and ``Dr.med``), plus trailing ``MD``, ``PhD``, ``Jr``, and
    ``Sr`` with their supported punctuation and comma variants, and trailing
    commas and semicolons. Whitespace is collapsed to single spaces.
    Arbitrary short tokens such as ``X. Y.`` are not stripped.

    The result is idempotent: normalizing it again returns it unchanged (issue
    #1215). That matters because a Candidate History record merged from more
    than one source record (issue #444) deliberately stores this normalized
    display in its union ``primary_authors``, and that stored value is
    normalized again wherever identities are compared. Raw author values
    otherwise remain unchanged in candidate and editor-facing data.
    """
    if _cacheable(value):
        try:
            return _cached_author_display(value)
        except _LongResult as long:
            return cast(str, long.result)
    return _author_display(value)


def normalize_isbn(raw: str) -> str:
    """Strip hyphens and spaces from an ISBN for identity comparison.

    Returns an empty string for blank input so callers can treat
    missing and whitespace-only ISBNs the same way.
    """
    value = str(raw or "").strip()
    if not value:
        return ""
    return value.replace("-", "").replace(" ", "")


# ── Identity comparison helpers (issue #275 review item A6) ─────────────


def normalized_identity_key(mention: dict[str, Any]) -> str:
    """Compute the exact normalized work-identity key for one mention."""
    title = normalize_work_title(str(mention.get("title", "")))
    authors = " & ".join(
        normalize_identity_text(normalize_author_display(str(author))) for author in mention.get("primary_authors", [])
    )
    return f"{title}|{authors}"


def normalized_contributor_set(mention: dict[str, Any]) -> frozenset[str]:
    """Return normalized contributor identities, splitting at ``&`` and a spaced slash.

    The spaced slash matters for records stored before admission split such
    values (issue #756): a stored ``A / B`` must still share an author with a
    newly admitted ``A``, ``B``, or the same book becomes a second candidate.
    """
    contributors: set[str] = set()
    for author in mention.get("primary_authors", []):
        contributors.update(_author_contributors(str(author)))
    return frozenset(contributors)


def _contributors(author: str) -> frozenset[str]:
    contributors: set[str] = set()
    for component in AUTHOR_LIST_SEPARATOR.split(author):
        if not component.strip():
            continue
        normalized = normalize_author_identity(normalize_author_display(component))
        if normalized:
            contributors.add(normalized)
    return frozenset(contributors)


_cached_contributors = _kept_when_short(_contributors)


def _author_contributors(author: str) -> frozenset[str]:
    """The normalized identities one stored author value names."""
    if _cacheable(author):
        try:
            return _cached_contributors(author)
        except _LongResult as long:
            return cast(frozenset[str], long.result)
    return _contributors(author)


def normalized_title(mention: dict[str, Any]) -> str:
    """Normalized title (subtitle-insensitive)."""
    return normalize_work_title(str(mention.get("title", "")))


def normalized_isbn(mention: dict[str, Any]) -> str:
    """Normalized nonblank ISBN, or ''."""
    return normalize_isbn(str(mention.get("isbn", "")))


def identity_isbn(mention: dict[str, Any]) -> str:
    """Return the mention ISBN that may serve as identity proof, or ``''``.

    A grounded learned ISBN is discovery-only metadata: it helps discovery
    find a page but must never prove that two mentions are the same work
    (issue #531).  A mention marked ``isbn_discovery_only`` therefore
    contributes no ISBN to identity matching.  Unmarked ISBNs keep the
    historical strong-rule behavior.
    """
    if bool(mention.get("isbn_discovery_only", False)):
        return ""
    return normalized_isbn(mention)


def _match_isbn_pair(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True when the pair shares a normalized nonblank ISBN (Rule 2).

    An ISBN marked discovery-only is ignored here: equal learned ISBNs are
    not proof that two mentions are the same work.
    """
    isbn_a = identity_isbn(a)
    isbn_b = identity_isbn(b)
    return bool(isbn_a and isbn_b and isbn_a == isbn_b)


def _match_shared_author_pair(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True for the non-ISBN rule: same work title and one shared author."""
    title_a = normalized_title(a)
    title_b = normalized_title(b)
    if not title_a or title_a != title_b:
        return False
    contributors_a = normalized_contributor_set(a)
    contributors_b = normalized_contributor_set(b)
    return bool(contributors_a and contributors_b and contributors_a & contributors_b)


def mentions_are_identity_match(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Conservative identity match using the strong ISBN or work-author rule.

    A non-ISBN pair matches only when both mentions have the same nonblank
    normalized work title and share at least one normalized primary author.
    ISBN equality remains a strong work identity signal and can override
    different titles or authors.
    """
    return _match_isbn_pair(a, b) or _match_shared_author_pair(a, b)


# ── Deterministic canonical mention rank ─────────────────────────────────


def mention_canonical_rank(mention: dict[str, Any]) -> tuple[int, int, int, int, str, str, str, str]:
    """Deterministic rank for picking a canonical mention from a merged group.

    Lower values preferred.  Ties broken by increasingly specific fields
    until reaching a stable full-record tie-breaker.
    """
    contribs = normalized_contributor_set(mention)
    has_contributors = int(not contribs)  # 0 = has contributors (preferred), 1 = empty
    # Narrower nonempty contributor list preferred.
    contrib_size = len(contribs) if contribs else 0
    # Natural non-comma author display preferred.
    uses_comma = int(any("," in str(a) for a in mention.get("primary_authors", []) if str(a).strip()))
    # Subtitle-free title preferred.
    raw_title = str(mention.get("title", ""))
    has_subtitle = int(":" in raw_title)
    # Normalized identity key tie-breaker.
    ident_key = normalized_identity_key(mention)
    # Stable tie-breakers: raw title, raw authors, ISBN, then full-record.
    raw_authors = "|".join(str(a) for a in mention.get("primary_authors", []))
    isbn = normalized_isbn(mention)
    full_key = (
        raw_title
        + "|"
        + raw_authors
        + "|"
        + isbn
        + "|"
        + str(mention.get("publisher", ""))
        + "|"
        + str(mention.get("candidate_category", ""))
    )
    return (
        has_contributors,
        contrib_size,
        uses_comma,
        has_subtitle,
        ident_key,
        raw_title,
        raw_authors,
        full_key,
    )


def pick_canonical_mention(mentions: list[dict[str, Any]]) -> dict[str, Any]:
    """Pick the canonical mention from a merged group by deterministic rank."""
    return min(mentions, key=mention_canonical_rank)

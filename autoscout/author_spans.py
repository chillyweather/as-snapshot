"""Grounded author spans: when visible text names a person, and where a marked byline's primary author ends.

The exact-list probe reads an entry's author with these rules (Issue #334),
and exact-list grounding cuts a scoped card's marked byline by the same rule
(Issue #1316), so a translator or co-writer after the primary author never
grounds as a primary author. The module depends on nothing but ``re``, so
both ``autoscout.source_page_identity`` and ``autoscout.source_feasibility``
can import it.
"""

from __future__ import annotations

import re

# Explicit primary-author marker prefixes, matched against visible entry
# context after the title/rank/action labels are stripped. The collector uses
# the stricter colon form below for anchor text so titles containing ``By`` do
# not become author links; the feasibility seam uses this broader locale-aware
# form for visible marker runs.
AUTHOR_MARKER_RE = re.compile(
    r"^\s*(?:(?:by|von|par)\s*:?\s+|(?:от|de|di|author)\s*:\s*|автор\s*:\s*)",
    flags=re.IGNORECASE,
)


_NON_AUTHOR_TOKENS = frozenset(
    {
        "hardcover",
        "paperback",
        "ebook",
        "e-book",
        "audiobook",
        "audio",
        "audible",
        "kindle",
        "nook",
        "edition",
        "volume",
        "boxed",
        "set",
        "signed",
        "copy",
        "reading",
        "listen",
        "listening",
        "preorder",
        "pre-order",
        "buy",
        "shop",
        "read",
        "more",
        "learn",
        "details",
        "excerpt",
        "review",
        "reviews",
        "trailer",
        "series",
        "collection",
        "book",
        "books",
        "novel",
        "novels",
        "out",
        "now",
        "soon",
        "coming",
        "available",
        "new",
        "free",
        "sample",
        "play",
        "add",
        "cart",
        "wishlist",
        "share",
        "save",
        "print",
        "email",
        "isbn",
        "price",
        # Narrative and list-label terms: prose such as "Winner of the
        # annual prize" or "A sweeping history of Europe" must never be read
        # as a primary author (Issue #334 review). Deterministic token
        # rejection only - no model, network, or semantic matching.
        "winner",
        "winners",
        "annual",
        "prize",
        "prizes",
        "shortlist",
        "shortlisted",
        "longlist",
        "longlisted",
        "nominee",
        "nominees",
        "nominated",
        "finalist",
        "finalists",
        "award",
        "awards",
        "awarded",
        "jury",
        "judge",
        "judges",
        "judging",
        "judged",
        "category",
        "categories",
        "selection",
        "selections",
        "selected",
        "announced",
        "announces",
        "announcement",
        "presented",
        "presenting",
        "presentation",
        # Narrative prose terms: a rejected term anywhere in the contiguous
        # fallback span fails the whole span closed, so descriptive copy
        # such as "A sweeping history of Europe" is never stitched into a
        # non-contiguous author (Issue #334).
        "sweeping",
        "history",
        "story",
        "stories",
        "memoir",
        "memoirs",
        "biography",
        "biographies",
        "autobiography",
        "epic",
        # Generic connector/function words: they never carry the author name
        # and must not keep narrative prose above the two-word threshold.
        "of",
        "the",
        "a",
        "an",
        "and",
        "or",
        "for",
        "to",
        "in",
        "on",
        "at",
        "by",
        "with",
        "from",
        "as",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "has",
        "have",
        "had",
        "it",
        "its",
        "this",
        "that",
        "these",
        "those",
        "their",
        "her",
        "his",
        # Prose prepositions and connective adverbs: the same connector class
        # as above, so descriptive copy such as "Powerful Exploration Across
        # Europe" fails closed in every path - bare text, explicit marker,
        # and author-marked element alike. These are common function words,
        # never name particles and never standalone name words (Issue #334
        # review).
        "across",
        "through",
        "throughout",
        "over",
        "under",
        "above",
        "below",
        "beneath",
        "between",
        "beyond",
        "behind",
        "beside",
        "besides",
        "during",
        "within",
        "without",
        "among",
        "amongst",
        "along",
        "alongside",
        "around",
        "toward",
        "towards",
        "upon",
        "inside",
        "outside",
        "against",
        "despite",
        "except",
        "until",
        "since",
    }
)

# One Unicode letter in any script: accented Latin (é, ü, ō), extended
# Latin (Ł, Đ), and Cyrillic (Ё, й, ґ) all count. Python's ``\w`` in the
# default Unicode mode covers every letter; excluding digits and underscore
# leaves exactly letters, so a name such as "Łukasz Orbitowski" keeps its
# first character (Issue #334 review).
_LETTER = r"[^\W\d_]"
# Unicode combining marks (Mn/Mc): decomposed accents such as the combining
# acute in "Lu\u0301kasz" are not letters and not ``\w``, but they belong to
# the visible spelling of a name and must stay in the contiguous author
# token, never splitting or dropping the decomposed accent (Issue #334
# review). The ranges cover Combining Diacritical Marks, Extended, and
# Supplement blocks plus Combining Half Marks.
_COMBINING_MARKS = r"\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f"
_LETTER_OR_MARK = rf"(?:{_LETTER}|[{_COMBINING_MARKS}])"
_LETTER_OR_PUNCT = rf"(?:{_LETTER_OR_MARK}|'|’|\.|\-)"
_AUTHOR_WORD = rf"{_LETTER}(?:{_LETTER_OR_PUNCT})*"
_AUTHOR_PERSON_RE = re.compile(rf"{_AUTHOR_WORD}(?:\s+{_AUTHOR_WORD})*")
_AUTHOR_SPAN_RE = re.compile(
    rf"(?P<span>{_AUTHOR_WORD}(?:\s+{_AUTHOR_WORD})*(?:,\s*{_AUTHOR_WORD}(?:\s+{_AUTHOR_WORD})*)*)"
)
_AUTHOR_LIST_SEPARATOR_RE = re.compile(r"(?<!\w)(?:and|&)(?!\w)", flags=re.IGNORECASE)


def _strip_rank_prefix(text: str) -> str:
    return re.sub(
        r"^(?:\d{1,3}(?:st|nd|rd|th)?[.)]?\s*|#\s*\d+\s*|№\s*\d+\s*|rank\s+\d+\s*)+",
        "",
        text,
        flags=re.IGNORECASE,
    )


# Where a marked author span ends. Text after a ``·``, ``|``, dash or
# parenthesis is not the author, and text after the first ``;`` or the word
# ``with`` names a secondary contributor (a co-writer, translator or
# photographer), as in "by Kai Bird with Susan Goldmark" or "by Marzio G.
# Mian ; translated by Elettra Pauletto" (Issue #1311).
_MARKER_AUTHOR_END_RE = re.compile(r"\s*[·|—–(;]\s*")
# "with" as a word of its own, between whitespace.
_MARKER_AUTHOR_WITH_RE = re.compile(r"(?<!\S)with\s+", flags=re.IGNORECASE)
# A quoted nickname inside a contributor's name, as in 'Robert “Scoop” Jackson' (Issue #1316).
_QUOTED_NICKNAME_RE = re.compile(r"\s+[“\"‘][^“”\"‘’]+[”\"’](?=\s)")


def _marker_author_span(text: str) -> str:
    """Cut *text* at its first separator, and at a "with" that names a secondary contributor.

    "with" ends the span only when the text after it is a grounded person
    name of at least two words, or a list of such names, so "Made With Care"
    stays whole and fails closed. A comma typed with a space before it, as
    in "Michael Feinstein , Josh Getlin & Heidi Evans", is read as a comma,
    and a quoted nickname, as in 'Robert “Scoop” Jackson', is left out of
    the check.
    """
    span = _MARKER_AUTHOR_END_RE.split(text, maxsplit=1)[0]
    for match in _MARKER_AUTHOR_WITH_RE.finditer(span):
        contributors = _QUOTED_NICKNAME_RE.sub("", re.sub(r"\s+,", ",", span[match.end() :])).strip(" .,:»«\"'")
        if _grounded_author_span(contributors, min_words=2):
            return span[: match.start()]
    return span


def marked_byline_primary(text: str) -> str | None:
    """Return the primary part of a marked byline, or ``None`` when *text* carries no author marker.

    The part after the ``by``/``von``-style marker, cut at its first
    secondary contributor (:func:`_marker_author_span`), so "by Rosa Montero
    ; translated by Lindsey Ford" gives "Rosa Montero" and "by Kai Bird with
    Susan Goldmark" gives "Kai Bird". The probe validates it as a name
    (:func:`_marker_author`); exact-list grounding requires a scoped card's
    submitted primary authors to come from it (Issue #1316).
    """
    candidate = _strip_rank_prefix(re.sub(r"\s+", " ", text).strip())
    match = AUTHOR_MARKER_RE.match(candidate)
    if match is None:
        return None
    return _marker_author_span(candidate[match.end() :].strip()).strip(" .,;:»«\"'")


# A standalone "with" before a capitalised word, as in "by Kai Bird with Cher".
_GROUNDING_WITH_RE = re.compile(r"(?<!\S)with\s+(?=\w)", flags=re.IGNORECASE)


def marked_byline_grounding_primary(text: str) -> str | None:
    """Return the part of a marked byline a grounded primary author must come from, or ``None`` unmarked.

    The primary part (:func:`marked_byline_primary`), cut further at a
    standalone "with" followed by a word that starts with an uppercase
    letter, so the single-name co-writer of "by Kai Bird with Cher" never
    grounds as an author. Grounding reads this; the probe's own author
    (:func:`_marker_author`) keeps the primary part, so "By: Made With Care"
    still names no author there (Issue #1316).
    """
    primary = marked_byline_primary(text)
    if primary is None:
        return None
    for match in _GROUNDING_WITH_RE.finditer(primary):
        if primary[match.end()].isupper():
            return primary[: match.start()].strip(" .,;:»«\"'")
    return primary


def _marker_author(text: str) -> str:
    """Author text after an explicit ``by:``/``von:``-style marker, if any.

    The marker is grounded author evidence, so the extracted span is
    validated with the relaxed grounded-span policy
    (:func:`_grounded_author_span`) rather than the bare-text fallback: a
    single-word name stays possible, an ordinary multiword name is
    accepted, but narrative/function/list-label terms and connector words
    still fail the span closed, so "By: Powerful Exploration Across Europe"
    never becomes an author (Issue #334 review). The span ends at the first
    secondary contributor, so "by Kai Bird with Susan Goldmark" gives "Kai
    Bird" (Issue #1311). "with" ends the span only as a word of its own
    before a grounded name of two words or more, the contributor's, so
    "By: Made With Care" stays whole and fails closed, and "Anna
    With-Sørensen" is one name."""
    primary = marked_byline_primary(text)
    if primary is None:
        return ""
    return _grounded_author_span(primary, min_words=1)


# Common lowercase name particles. A grounded author span may contain them
# even though every other word must be title-cased/name-like, so "van der
# Berg" and "Мария фон Трапп" parse while prose such as "Powerful
# exploration across Europe" fails closed on its lowercase non-particle
# word "across" (Issue #334 review).
_NAME_PARTICLES = frozenset(
    {
        # Romance particles.
        "de",
        "di",
        "da",
        "del",
        "della",
        "delle",
        "dei",
        "d'",
        "l'",
        "la",
        "le",
        "du",
        "des",
        "dos",
        "das",
        "y",
        "e",
        "i",
        # Germanic particles.
        "van",
        "von",
        "vom",
        "der",
        "den",
        "ten",
        "ter",
        "zu",
        "zum",
        "zur",
        # Arabic/Semitic particles.
        "al",
        "el",
        "ibn",
        "ben",
        "bin",
        "abu",
        "abd",
        "um",
        # Celtic particles.
        "mac",
        "mc",
        "o'",
        "m'",
        "nic",
        # Slavic name particles (Cyrillic and Latin).
        "фон",
        "ван",
        "ди",
        "дель",
        # Saint marker: "St. Petersburg".
        "st",
        "st.",
    }
)


def _name_like_word(word: str) -> bool:
    """True when one grounded-author word is a plausible name word.

    A word is name-like when it starts with an uppercase letter in any
    script (Latin, accented, extended, or Cyrillic) or when it is a known
    lowercase name particle. Lowercase prose words such as "across" are
    never name-like, so descriptive copy fails the whole span closed
    instead of becoming an invented author (Issue #334 review)."""
    if word and word[0].isupper():
        return True
    return word.casefold() in _NAME_PARTICLES


def _grounded_person_span(text: str, *, min_words: int) -> str:
    """Validate one person or conservative comma-separated person list.

    Commas are structural separators, not disposable punctuation. Validate
    each segment independently and return the normalized captured span, so a
    display such as ``Jane Doe, John Smith`` stays exactly that display.
    """
    person = re.sub(r"\s+", " ", text).strip()
    match = _AUTHOR_SPAN_RE.fullmatch(person)
    if match is None:
        return ""
    span = match.group("span") or ""
    for segment in span.split(","):
        segment_match = _AUTHOR_PERSON_RE.fullmatch(segment.strip())
        if segment_match is None:
            return ""
        words = segment.split()
        if len(words) < min_words:
            return ""
        if any(word.casefold() in _NON_AUTHOR_TOKENS for word in words):
            return ""
        if all(word.islower() for word in words):
            # A deliberate lowercase name ("bell hooks"), at most two words;
            # a longer all-lowercase segment is prose and fails closed.
            if len(words) > 2:
                return ""
        elif not all(_name_like_word(word) for word in words):
            return ""
    return span


def _grounded_author_span(text: str, *, min_words: int = 1) -> str:
    """Validate one grounded author or a deterministic coauthor display.

    Grounded structure is an explicit ``By``/``Author`` marker, an
    author-marked element, or a typed author link. Each person segment must
    be a complete name-like span. ``and`` and ``&`` are the only accepted
    coauthor separators, so connector words are never deleted from prose to
    invent an author list. An Oxford comma immediately before ``and`` or
    ``&`` belongs to that separator and is accepted without changing the
    returned display. The returned display preserves the visible spelling and
    separator text after whitespace normalization (Issue #334 review)."""
    candidate = re.sub(r"\s+", " ", text).strip()
    if not candidate:
        return ""
    separators = list(_AUTHOR_LIST_SEPARATOR_RE.finditer(candidate))
    if not separators:
        return _grounded_person_span(candidate, min_words=min_words)
    start = 0
    for separator in separators:
        segment = candidate[start : separator.start()].rstrip()
        if segment.endswith(","):
            segment = segment[:-1].rstrip()
        if not _grounded_person_span(segment, min_words=min_words):
            return ""
        start = separator.end()
    if not _grounded_person_span(candidate[start:], min_words=min_words):
        return ""
    return candidate

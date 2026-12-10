"""Categories of one source whose stored cards leave the review (Issue #1205).

A source that starts to collect only some categories of its page leaves the
books of the others in Candidate History. It declares
``hidden_card_categories``, the stored category values of those books, and
the review withholds a card that only this source reported under one of
them. ``hidden_card_exceptions`` names the books that stay although their
category is listed, each by title and author.

Like the other withheld cards (#1025) this is judged on every render and
written nowhere: removing the declaration returns the cards.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from autoscout.identity import normalize_author_identity
from autoscout.source_metadata import PAGE_CATEGORY_ALLOWLIST_FIELD

HIDDEN_CARD_CATEGORIES_FIELD = "hidden_card_categories"
HIDDEN_CARD_EXCEPTIONS_FIELD = "hidden_card_exceptions"
_EXCEPTION_KEYS = {"title", "author"}


@dataclass(frozen=True)
class CategoryHide:
    """The withheld categories of one source, and the books that stay."""

    source_name: str
    categories: frozenset[str]
    exceptions: frozenset[tuple[str, str]] = frozenset()

    def hides(self, record: Mapping[str, Any]) -> bool:
        """Whether a card that only this source reported is withheld for its category."""
        if str(record.get("candidate_category", "") or "").strip() not in self.categories:
            return False
        title = normalize_author_identity(str(record.get("title", "")))
        authors = record.get("primary_authors")
        names = [normalize_author_identity(str(author)) for author in authors] if isinstance(authors, list) else []
        return not any((title, name) in self.exceptions for name in names)


def hidden_card_categories_error(source: Mapping[str, Any]) -> str:
    """Return an error naming an unusable declaration, or ``""``."""
    if HIDDEN_CARD_EXCEPTIONS_FIELD in source and HIDDEN_CARD_CATEGORIES_FIELD not in source:
        return f"{HIDDEN_CARD_EXCEPTIONS_FIELD} requires {HIDDEN_CARD_CATEGORIES_FIELD}"
    if HIDDEN_CARD_CATEGORIES_FIELD not in source:
        return ""
    categories = source[HIDDEN_CARD_CATEGORIES_FIELD]
    if (
        not isinstance(categories, list)
        or not categories
        or any(not isinstance(value, str) or not value.strip() for value in categories)
        or len({value.strip() for value in categories}) != len(categories)
    ):
        return f"{HIDDEN_CARD_CATEGORIES_FIELD} must be a non-empty list of different nonblank categories"
    collected = source.get(PAGE_CATEGORY_ALLOWLIST_FIELD)
    if isinstance(collected, list) and (
        both := {str(value).strip().casefold() for value in collected}
        & {value.strip().casefold() for value in categories}
    ):
        return f"{HIDDEN_CARD_CATEGORIES_FIELD} must not list a collected category: {', '.join(sorted(both))}"
    exceptions = source.get(HIDDEN_CARD_EXCEPTIONS_FIELD, [])
    if HIDDEN_CARD_EXCEPTIONS_FIELD in source and not exceptions:
        return f"{HIDDEN_CARD_EXCEPTIONS_FIELD} must be a non-empty list when it is declared"
    if not isinstance(exceptions, list) or any(
        not isinstance(entry, Mapping)
        or set(entry) != _EXCEPTION_KEYS
        or any(not isinstance(value, str) or not normalize_author_identity(value) for value in entry.values())
        for entry in exceptions
    ):
        return f"{HIDDEN_CARD_EXCEPTIONS_FIELD} entries must state a nonblank title and author, and nothing else"
    return ""


def category_hides(sources: Iterable[Any]) -> tuple[CategoryHide, ...]:
    """The category declarations of *sources*; ``ValueError`` for an unusable one, so it never reads as none."""
    hides: list[CategoryHide] = []
    for source in sources:
        if not isinstance(source, Mapping):
            continue
        error = hidden_card_categories_error(source)
        if error:
            raise ValueError(f"{source.get('name', '')}: {error}")
        name = str(source.get("name", "")).strip()
        if not name or HIDDEN_CARD_CATEGORIES_FIELD not in source:
            continue
        hides.append(
            CategoryHide(
                name,
                frozenset(value.strip() for value in source[HIDDEN_CARD_CATEGORIES_FIELD]),
                frozenset(
                    (normalize_author_identity(entry["title"]), normalize_author_identity(entry["author"]))
                    for entry in source.get(HIDDEN_CARD_EXCEPTIONS_FIELD, [])
                ),
            )
        )
    return tuple(hides)

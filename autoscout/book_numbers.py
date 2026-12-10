"""The permanent number of a book, the one the editor dictates (#1246).

A book gets its number once, when it first enters Candidate History, and
keeps it: a re-render, a new fit score, a hide, a merge or an archive
backfill never changes it, and no number is ever given twice.

The number lives in the identity alias table, in the metadata of the durable
Candidate ID it was given to (``book_number``). The table never drops the
metadata of an ID, a retired one included, so the highest number ever given
is the highest number the table holds: merging the highest-numbered book
away or hiding it does not lower it. Both State Store backends keep each ID's
metadata whole, which is why the number is stored there and not as a field
of its own at the top of the table.

When books are merged, every merged ID keeps the number it was given. The
book shows the lowest of them, and every one of them looks up to the
surviving ID through the table's redirects.

Numbering starts with the one-time ``number-books`` command, which numbers
the books already in Candidate History by their first-seen date. Until then
no table holds a number and the writers of Candidate History give none, so
the first numbers go to the oldest books, not to the books of the next run.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from autoscout.candidate_identity import BOOK_NUMBER_FIELD
from autoscout.candidate_identity import candidate_id_for
from autoscout.candidate_identity import effective_candidate_id
from autoscout.candidate_identity import stored_candidate_id_for_alias

# More digits than any book number can have; a longer text is no number and
# is never converted, since Python refuses to convert one over 4300 digits.
MAX_BOOK_NUMBER_DIGITS = 12


def parse_book_number(text: str) -> int | None:
    """The book number *text* names, with or without a leading ``#``; None when it names none."""
    digits = text.strip().removeprefix("#")
    if not (digits.isascii() and digits.isdigit()) or len(digits) > MAX_BOOK_NUMBER_DIGITS:
        return None
    number = int(digits)
    return number if number > 0 else None


def history_durable_id(record: Mapping[str, Any], table: dict[str, Any]) -> str:
    """The surviving durable ID of a Candidate History record or review row, or "" when it names none.

    A record without a ``candidate_id`` takes the ID its identity key is an
    alias of, else the ID a first assignment would give that key.
    """
    explicit = str(record.get("candidate_id", "") or "").strip()
    if explicit:
        return effective_candidate_id(explicit, table)
    key = str(record.get("identity_key", "") or "").strip()
    if not key:
        return ""
    return effective_candidate_id(stored_candidate_id_for_alias(table, key) or candidate_id_for(key), table)


def _given_numbers(table: dict[str, Any]) -> dict[str, int]:
    """Every durable ID of *table* that was given a number, with that number."""
    candidates = table.get("candidates", {})
    if not isinstance(candidates, dict):
        return {}
    return {
        str(candidate_id): metadata[BOOK_NUMBER_FIELD]
        for candidate_id, metadata in candidates.items()
        if isinstance(metadata, dict) and isinstance(metadata.get(BOOK_NUMBER_FIELD), int)
    }


@dataclass(frozen=True)
class BookNumbers:
    """The numbers of one alias table, read once: the number of a book, and the book of a number."""

    _table: dict[str, Any]
    _shown: dict[str, int]
    _book_of: dict[int, str]

    @classmethod
    def of(cls, table: dict[str, Any]) -> BookNumbers:
        given = _given_numbers(table)
        book_of = {number: effective_candidate_id(candidate_id, table) for candidate_id, number in given.items()}
        shown: dict[str, int] = {}
        for number, survivor in book_of.items():
            shown[survivor] = min(number, shown.get(survivor, number))
        return cls(table, shown, book_of)

    def of_record(self, record: Mapping[str, Any]) -> int | None:
        """The number a record's book shows, the lowest its merged IDs hold; None when it has none."""
        durable_id = history_durable_id(record, self._table)
        return self._shown.get(durable_id) if durable_id else None

    def book(self, number: int) -> str | None:
        """The surviving durable ID *number* names, a retired number included; None for a number never given."""
        return self._book_of.get(number)

    def retired(self) -> dict[int, str]:
        """Each number a merge set aside, with the surviving ID it names."""
        return {
            number: survivor for number, survivor in sorted(self._book_of.items()) if self._shown[survivor] != number
        }

    def highest(self) -> int:
        """The highest number ever given, 0 before numbering starts."""
        return max(self._book_of, default=0)


@dataclass(frozen=True)
class BookNumberAssignment:
    """One number given to one book."""

    number: int
    candidate_id: str
    first_seen_date: str
    title: str


def _first_seen(record: Mapping[str, Any]) -> str:
    return str(record.get("first_seen_date", "") or "").strip()


def number_books(table: dict[str, Any], history: Iterable[Any], *, start: bool = False) -> list[BookNumberAssignment]:
    """Give each book of *history* that has no number the next one, and record it in *table*.

    Every writer that can add a book to Candidate History calls this before
    it saves the table. The books are numbered by first-seen date, oldest
    first, then by durable ID; a book without a date comes after every dated
    one. The first number is one more than the highest ever given.

    Before numbering has started (no number in *table*) nothing is given,
    unless *start* is set: that is the one-time ``number-books`` command.
    Returns the numbers given, in order.
    """
    numbers = BookNumbers.of(table)
    if not start and numbers.highest() == 0:
        return []
    earliest: dict[str, Mapping[str, Any]] = {}
    for record in history:
        if not isinstance(record, Mapping):
            continue
        durable_id = history_durable_id(record, table)
        if not durable_id or numbers.of_record({"candidate_id": durable_id}) is not None:
            continue
        held = earliest.get(durable_id)
        if held is None or _date_order(record) < _date_order(held):
            earliest[durable_id] = record
    ordered = sorted(earliest.items(), key=lambda item: (_date_order(item[1]), item[0]))
    candidates = table.setdefault("candidates", {})
    assignments: list[BookNumberAssignment] = []
    for offset, (durable_id, record) in enumerate(ordered, start=1):
        number = numbers.highest() + offset
        metadata = candidates.setdefault(durable_id, {"candidate_id": durable_id})
        metadata[BOOK_NUMBER_FIELD] = number
        assignments.append(
            BookNumberAssignment(number, durable_id, _first_seen(record), str(record.get("title", "") or ""))
        )
    return assignments


def _date_order(record: Mapping[str, Any]) -> tuple[bool, str]:
    first_seen = _first_seen(record)
    return (not first_seen, first_seen)

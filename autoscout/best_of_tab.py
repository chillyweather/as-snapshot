"""The review tab «Лучшее за <год>»: undecided books on the year's best-of lists (#1305).

The tab reads the ``year_end_lists`` field every review row carries
(``year_end_list.row_year_end_list_fields``). Its year is the latest year of a
``best-of`` list among the rows; ``anticipated`` lists and the best-of lists
of earlier years are left out. A book with an editor decision never appears,
and one list is enough for a book without one. The tab orders its books by the
number of lists, most-listed first, and keeps the review's order among books
on as many lists. It has no books, and the page leaves it out, when every
listed book already has a decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from autoscout.review_dates import reading_order
from autoscout.review_dates import russian_count
from autoscout.year_end_list import LIST_KIND_BEST_OF
from autoscout.year_end_list import YEAR_END_LISTS_FIELD

BEST_OF_TAB = "bestof"
# The header of the column that shows the added date elsewhere.
BEST_OF_COUNT_LABEL = "Списков"


@dataclass(frozen=True)
class BestOfTab:
    """The tab's year, its books in order, and the count of listed books with a decision."""

    year: int
    rows: list[dict[str, Any]]
    decided: int

    @property
    def label(self) -> str:
        return best_of_label(self.year)

    @property
    def note(self) -> str:
        return best_of_note(len(self.rows) + self.decided, self.decided, len(self.rows))


def _best_of_entries(row: dict[str, Any]) -> list[dict[str, Any]]:
    entries = row.get(YEAR_END_LISTS_FIELD)
    return [
        entry
        for entry in (entries if isinstance(entries, list) else [])
        if isinstance(entry, dict) and entry.get("kind") == LIST_KIND_BEST_OF and isinstance(entry.get("year"), int)
    ]


def best_of_year(rows: list[dict[str, Any]]) -> int | None:
    """The latest year of a best-of list among *rows*, or ``None`` when no row is on one."""
    years = [entry["year"] for row in rows for entry in _best_of_entries(row)]
    return max(years) if years else None


def best_of_list_names(row: dict[str, Any], year: int) -> list[str]:
    """The source names of the row's best-of lists of *year*, each once, in the row's order."""
    names: list[str] = []
    for entry in _best_of_entries(row):
        name = str(entry.get("source_name", "")).strip()
        if entry["year"] == year and name and name not in names:
            names.append(name)
    return names


def _has_decision(row: dict[str, Any]) -> bool:
    return bool(str(row.get("editor_status", "") or "").strip())


def best_of_tab(rows: list[dict[str, Any]]) -> BestOfTab | None:
    """The tab's content, or ``None`` when it has no book to show."""
    year = best_of_year(rows)
    if year is None:
        return None
    listed = [row for row in reading_order(rows) if best_of_list_names(row, year)]
    undecided = [row for row in listed if not _has_decision(row)]
    if not undecided:
        return None
    # ``sorted`` is stable: books on as many lists keep the review's order.
    ordered = sorted(undecided, key=lambda row: -len(best_of_list_names(row, year)))
    return BestOfTab(year=year, rows=ordered, decided=len(listed) - len(undecided))


def best_of_label(year: int) -> str:
    """The tab's label: «Лучшее за 2026»."""
    return f"Лучшее за {year}"


def best_of_note(listed: int, decided: int, shown: int) -> str:
    """The line under the tab's heading: the books on the lists, those with a decision, those the tab shows."""
    return f"В списках {russian_count(listed, 'книга', 'книги', 'книг')}: по {decided} решение уже принято, здесь остальные {shown}."

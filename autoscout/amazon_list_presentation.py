"""Presentation of the Amazon List Mark on the review (#1323, parent #1317).

Each marketplace entry of the mark is one line of plain text, in the mark's
order, that starts with the site's name as the entry names it: «Amazon.com:
4,6 · 12 345 оценок · № 32 в Biographies & Memoirs, 9 декабря». Category
names stay as the site shows them; numbers are written the Russian way
whatever the site, a decimal comma in the rating and a no-break space
between thousands. No line carries a value of another entry.

Every position carries the date of its snapshot. The rating's date is added,
in brackets after the rating, only when it is none of the dates the line
already shows: the positions' dates, or the last date the book was seen on a
list of that site when it is on none any more (its positions an empty list;
positions held in no usable shape are left out and never read as that).

The HTML card, the Markdown review, the editor CSV and the review cards all
read the lines from here, and Russian wording lives only here. A value the
mark does not hold in its expected shape renders no part, and an entry with
no part renders no line.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import date
from typing import Any

from autoscout.amazon_list_stage import amazon_lists_of
from autoscout.review_dates import russian_plural
from autoscout.review_dates import short_russian_date

DETAIL_LABEL = "Бестселлеры Amazon"
CSV_COLUMN = "Amazon lists"
# Between thousands of the number of ratings: a no-break space, so «12 345» never breaks across lines.
THOUSANDS_SEPARATOR = " "
PART_SEPARATOR = " · "

_RATING = re.compile(r"\d+(?:[.,]\d+)?")


def amazon_list_lines(row: Mapping[str, Any], run_date: str) -> list[str]:
    """The lines of the row's Amazon List Mark, one a marketplace entry, in the mark's order; [] without one."""
    entries = amazon_lists_of(row) or []
    return [line for line in (_entry_line(entry, run_date) for entry in entries) if line]


def _entry_line(entry: Mapping[str, Any], run_date: str) -> str:
    positions = entry.get("positions")
    position_parts: list[str] = []
    shown_dates: set[str] = set()
    for position in positions if isinstance(positions, list) else []:
        part = _position_part(position, run_date)
        if part:
            position_parts.append(part[0])
            shown_dates.add(part[1])
    # Only an entry on no list any more says until when it was; unusable positions say nothing.
    if positions == []:
        last_seen = _day(entry.get("last_seen"))
        if last_seen:
            position_parts.append(f"в списках бестселлеров до {short_russian_date(last_seen, run_date)}")
            shown_dates.add(last_seen)
    rating_parts = _rating_parts(entry)
    rating_date = _day(entry.get("rating_date"))
    if rating_parts and rating_date and rating_date not in shown_dates:
        rating_parts[-1] += f" (на {short_russian_date(rating_date, run_date)})"
    parts = rating_parts + position_parts
    if not parts:
        return ""
    return f"{_site_name(entry['marketplace'])}: {PART_SEPARATOR.join(parts)}"


def _position_part(position: Any, run_date: str) -> tuple[str, str] | None:
    """«№ 32 в Biographies & Memoirs, 9 декабря» and its ISO date; ``None`` for a malformed position."""
    if not isinstance(position, Mapping):
        return None
    rank = _count(position.get("rank"))
    name = position.get("display_name")
    day = _day(position.get("snapshot_date"))
    if not (rank and isinstance(name, str) and name.strip() and day):
        return None
    return f"№ {rank} в {' '.join(name.split())}, {short_russian_date(day, run_date)}", day


def _rating_parts(entry: Mapping[str, Any]) -> list[str]:
    parts = []
    rating = entry.get("rating")
    if isinstance(rating, str) and _RATING.fullmatch(rating.strip()):
        parts.append(rating.strip().replace(".", ","))
    count = _count(entry.get("ratings_count"))
    if count is not None:
        number = f"{count:,}".replace(",", THOUSANDS_SEPARATOR)
        parts.append(f"{number} {russian_plural(count, 'оценка', 'оценки', 'оценок')}")
    return parts


def _site_name(marketplace: str) -> str:
    """«amazon.com» → «Amazon.com»: the entry's own name with its first letter capitalised."""
    return marketplace[:1].upper() + marketplace[1:]


def _count(value: Any) -> int | None:
    """*value* when it is a whole number not below zero, else ``None``."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _day(value: Any) -> str:
    """The ISO date *value* holds, "" for anything else."""
    if not isinstance(value, str):
        return ""
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        return ""

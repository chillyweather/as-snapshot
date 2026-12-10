"""Year-End Lists: annual sources that list the year's best books or the next year's most anticipated (#1304).

A Year-End List is an annual source that declares ``list_kind``: ``best-of``
for a list of the year's best books, ``anticipated`` for a list of the next
year's most anticipated ones. The list year is the source's
``annual_edition.edition_year``; the kind carries no year of its own.

The kind is resolved by source name whenever it is needed, never stored on a
mention: Candidate History keeps only the last run's evidence, and the names
of earlier sources survive only in ``earlier_source_names``, so a stored mark
would be lost when a list drops out of the snapshot. This module reads the
source mappings only: no page, no state, no clock.
"""

from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from autoscout.annual_edition import ANNUAL_EDITION_FIELD
from autoscout.annual_edition import parse_annual_edition
from autoscout.annual_edition import validate_annual_edition_declaration

LIST_KIND_FIELD = "list_kind"
LIST_KIND_BEST_OF = "best-of"
LIST_KIND_ANTICIPATED = "anticipated"
LIST_KINDS: tuple[str, ...] = (LIST_KIND_BEST_OF, LIST_KIND_ANTICIPATED)

# Row field the review renderers read.
YEAR_END_LISTS_FIELD = "year_end_lists"

# The Material Change reason of a watched book that a Year-End List names for the first time.
NEW_YEAR_END_LIST_REASON = "new year-end list mention"
# The editor status the reason applies to: «Наблюдать».
WATCHED_EDITOR_STATUS = "maybe_watch"

# Same name as ``review_hiding.EARLIER_SOURCE_NAMES_FIELD``; that module reads
# the configuration, and the candidate model this one serves must not.
_EARLIER_SOURCE_NAMES_FIELD = "earlier_source_names"


@dataclass(frozen=True)
class YearEndList:
    """One configured Year-End List: its source name, kind and list year."""

    source_name: str
    kind: str
    year: int

    def as_row_entry(self) -> dict[str, Any]:
        return {"source_name": self.source_name, "kind": self.kind, "year": self.year}


def validate_list_kind_declaration(source: Mapping[str, Any]) -> str:
    """Return an error naming a malformed ``list_kind``, or ``""``.

    The key is optional. When present it must be one of ``LIST_KINDS`` and
    the source must declare an ``annual_edition``, whose ``edition_year`` is
    the list year.
    """
    if LIST_KIND_FIELD not in source:
        return ""
    value = source[LIST_KIND_FIELD]
    if not isinstance(value, str) or value not in LIST_KINDS:
        return f"{LIST_KIND_FIELD} must be one of: {', '.join(LIST_KINDS)}"
    if ANNUAL_EDITION_FIELD not in source:
        return f"{LIST_KIND_FIELD} requires an {ANNUAL_EDITION_FIELD} object, whose edition_year is the list year"
    return ""


def year_end_lists(sources: Iterable[Any]) -> dict[str, YearEndList]:
    """The configured Year-End Lists, by source name.

    Retired sources count: a book's evidence and ``earlier_source_names``
    still name them, and an annual rollover keeps the previous edition as a
    retired record with its own ``annual_edition`` and ``list_kind``. A source
    whose declaration does not validate, the annual cadence its
    ``annual_edition`` requires included, is left out; configuration
    validation reports it, but the review resolves the configuration without
    that validation.
    """
    lists: dict[str, YearEndList] = {}
    for source in sources:
        if not isinstance(source, Mapping) or LIST_KIND_FIELD not in source:
            continue
        if validate_list_kind_declaration(source) or validate_annual_edition_declaration(source):
            continue
        name = str(source.get("name", "")).strip()
        declared = parse_annual_edition(source)
        if name and declared is not None:
            lists[name] = YearEndList(name, str(source[LIST_KIND_FIELD]), declared.edition_year)
    return lists


def _evidence_names(evidence: Any) -> set[str]:
    items = [evidence] if isinstance(evidence, Mapping) else evidence if isinstance(evidence, list) else []
    return {name for item in items if isinstance(item, Mapping) and (name := str(item.get("source_name", "")).strip())}


def reported_source_names(record: Mapping[str, Any] | None) -> set[str]:
    """Every source a stored record names: its evidence and the sources of earlier runs."""
    if not record:
        return set()
    earlier = record.get(_EARLIER_SOURCE_NAMES_FIELD)
    names = {str(name).strip() for name in (earlier if isinstance(earlier, list) else [])}
    names |= _evidence_names(record.get("source_evidence"))
    names.discard("")
    return names


def row_year_end_list_fields(source_names: Iterable[str], lists: Mapping[str, YearEndList]) -> dict[str, Any]:
    """The Year-End List field of one review row: the lists among the sources that reported its book.

    Sorted by list year, then kind, then source name.
    """
    marked = [lists[name] for name in {str(name).strip() for name in source_names} if name in lists]
    marked.sort(key=lambda entry: (entry.year, entry.kind, entry.source_name))
    return {YEAR_END_LISTS_FIELD: [entry.as_row_entry() for entry in marked]}


def new_year_end_list_reasons(
    current_evidence: Any, history: Mapping[str, Any] | None, list_names: frozenset[str]
) -> list[str]:
    """The Material Change reason a watched book earns from a Year-End List it was not on before.

    Applies only when the stored record's editor status is ``maybe_watch``
    and the current evidence names a Year-End List that neither the stored
    evidence nor ``earlier_source_names`` names.
    """
    if not list_names or not history or str(history.get("editor_status", "")).strip() != WATCHED_EDITOR_STATUS:
        return []
    new_lists = (_evidence_names(current_evidence) & list_names) - reported_source_names(history)
    return [NEW_YEAR_END_LIST_REASON] if new_lists else []

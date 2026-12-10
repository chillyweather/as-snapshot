"""The author's other books already in Candidate History, for a review card (issue #1202).

The editor meets an author again and needs to recall what she decided on the
author's earlier books. A card lists every other Candidate History record
that shares one author with its book, with her latest decision and its date.

Authors are matched on ``normalized_contributor_set``, the set Candidate
identity matches on; one shared author links two books. A value that names no
person (a placeholder, «Varios autores», «Anonymous», a bare credential such as
«MD») never links. Stored values are admitted under today's rules first, as
Candidate identity admits legacy records (#854), so a stored comma list names
each of its people. A record that forms a probable pair with the card's book is
another record or edition of the same work, which the «Другое издание» line
already covers, so it is left out here; so is a record the review never shows
(a legacy non-book).

The order is decided books first, then undecided, each by title ignoring case. The decision
log only adds dates, so the order never depends on it (#1053, narrowed by #1202).
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from datetime import date
from typing import Any

from autoscout.author_admission import admitted_author_people
from autoscout.author_admission import is_placeholder_author
from autoscout.book_numbers import history_durable_id
from autoscout.candidate_identity import effective_candidate_id
from autoscout.editor_decisions import RETURN_DATE_ENTRY_FIELD
from autoscout.editor_decisions import RETURN_DATE_FIELD
from autoscout.editor_decisions import decision_log
from autoscout.identity import AUTHOR_LIST_SEPARATOR
from autoscout.identity import normalized_contributor_set
from autoscout.identity import stored_author_list
from autoscout.review_presentation import editor_status_label
from autoscout.review_presentation import history_record_title
from autoscout.source_eligibility import historical_record_source_eligibility_exclusion_reason
from autoscout.title_evidence import clean_title

# Collective names: many people, so never one author. Normalized forms.
_COLLECTIVE_AUTHORS = frozenset(
    {
        "varios autores",
        "autores varios",
        "varios",
        "vv aa",
        "aa vv",
        "vvaa",
        "aavv",
        "anonimo",
        "various authors",
        "various",
        "anonymous",
        "anon",
        "unknown",
        "unknown author",
    }
)


def _people(book: Mapping[str, Any]) -> frozenset[str]:
    # Split first, as the identity normalizer does, then admit each component under
    # today's rules (#854), so «MD & Ann Writer» names Ann Writer alone.
    authors = [
        person
        for author in stored_author_list(book.get("primary_authors"))
        for component in AUTHOR_LIST_SEPARATOR.split(author)
        for person in admitted_author_people(component)
    ]
    return frozenset(
        author
        for author in normalized_contributor_set({"primary_authors": authors})
        if author not in _COLLECTIVE_AUTHORS and not is_placeholder_author(author)
    )


def _line_and_order(record: Mapping[str, Any]) -> tuple[str, tuple[Any, ...]]:
    title = clean_title(history_record_title(record))
    status = str(record.get("editor_status", "") or "").strip()
    if not status:
        return f"«{title}» — без решения", (1, title.casefold(), title)
    decided_on = _decision_day(record, status)
    dated = f" ({decided_on.isoformat()})" if decided_on is not None else ""
    return f"«{title}» — {editor_status_label(status)}{dated}", (0, title.casefold(), title)


def _decision_day(record: Mapping[str, Any], status: str) -> date | None:
    """The date of the latest log entry that is the decision the record keeps now.

    After a merge a later entry of the same status may carry another note or
    return date than the record retained, so all three must match.
    """
    kept = (status, record.get("editor_note") or "", record.get(RETURN_DATE_FIELD) or None)
    for entry in reversed(decision_log(dict(record))):
        if (entry.get("status"), entry.get("note") or "", entry.get(RETURN_DATE_ENTRY_FIELD) or None) == kept:
            return _iso_day(entry.get("decision_date"))
    return None


def _iso_day(value: object) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def author_books_finder(
    history: list[Any], alias_table: dict[str, Any], pairs: list[dict[str, Any]]
) -> Callable[[Mapping[str, Any]], list[str]]:
    """Return a function giving a review row the lines of its author's other books.

    *pairs* are the probable pairs of *history* (``probable_duplicate_pairs``);
    a record paired with the row's book is not listed.
    """
    paired: dict[str, set[str]] = {}
    for pair in pairs:
        first, second = (effective_candidate_id(record["candidate_id"], alias_table) for record in pair["records"])
        paired.setdefault(first, set()).add(second)
        paired.setdefault(second, set()).add(first)

    by_author: dict[str, list[tuple[str, str, str, tuple[Any, ...]]]] = {}
    for record in history:
        if not isinstance(record, dict) or not str(record.get("identity_key", "")).strip():
            continue
        if historical_record_source_eligibility_exclusion_reason(record):
            continue
        line, order = _line_and_order(record)
        entry = (history_durable_id(record, alias_table), str(record["identity_key"]), line, order)
        for author in _people(record):
            by_author.setdefault(author, []).append(entry)

    def other_books(row: Mapping[str, Any]) -> list[str]:
        own_id = history_durable_id(row, alias_table)
        excluded = {own_id, *paired.get(own_id, ())}
        found: dict[str, tuple[tuple[Any, ...], str]] = {}
        for author in _people(row):
            for durable_id, identity_key, line, order in by_author.get(author, ()):
                if durable_id not in excluded:
                    found[identity_key] = ((*order, identity_key), line)
        return [line for _, line in sorted(found.values())]

    return other_books

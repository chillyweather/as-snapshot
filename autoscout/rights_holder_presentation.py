"""The card line on how the book's rights holder has answered Ourhouse (#1257).

The renderer builds it from committed files only: the rules file
(:mod:`autoscout.rights_holder_groups`), the run directory's
``rights-holder-track-record.json`` (:mod:`autoscout.rights_holder_record`)
and the editor's notes in effect (:mod:`autoscout.rights_holder_notes`, #1259),
never the Housedb cache. It is a note for the editor, never a filter: review
order, tabs, visibility and scores never read it, and nothing of it is stored
per Candidate. Russian wording lives only here.
"""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any

from autoscout.review_dates import long_russian_date
from autoscout.review_dates import russian_month
from autoscout.review_dates import russian_month_genitive
from autoscout.rights_holder_groups import HolderGroup
from autoscout.rights_holder_groups import HolderRules
from autoscout.rights_holder_notes import Note

DETAIL_LABEL = "Правообладатель и [издательство]"
# The row field the renderer fills for the HTML card and the cards snapshot; never written to state.
ROW_FIELD = "rights_holder_record"
# A group's record is shown from this many counted requests: those with status «Проблемы» plus those answered normally.
MIN_COUNTED_REQUESTS = 5
# Housedb's name of status id 7, the status the first count is of. The line is built from the aggregates
# file, which holds no status names, so the name is here; the card states the status, never a conclusion.
PROBLEMS_STATUS_NAME = "Проблемы"


def _record_text(name: str, record: Mapping[str, Any], since: str) -> str:
    """The group's counts, then the month of the latest request in each count above zero.

    The months are of the requests' creation dates, by status; deals and
    offers are a part of the requests with a normal answer.
    """
    problems = f"со статусом «{PROBLEMS_STATUS_NAME}»"
    text = (
        f"{name}: заявок {problems} — {record['refused']}, с обычным ответом — {record['answered']}, "
        f"из них сделок и предложений — {record['deals']} (заявки с {russian_month_genitive(since)})."
    )
    # Each count's latest month, in this order; the first item opens the sentence with «Последняя заявка».
    items = [
        (what, record[latest])
        for what, count, latest in (
            (problems, "refused", "latest_refused"),
            ("с обычным ответом", "answered", "latest_answered"),
            ("со сделкой или предложением", "deals", "latest_deal"),
        )
        if record[count] > 0
    ]
    if not items:
        return text
    parts = [
        f"{'Последняя заявка' if position == 0 else 'последняя'} {what} — {russian_month(month)}"
        for position, (what, month) in enumerate(items)
    ]
    return f"{text} {', '.join(parts)}."


def _note_text(note: Note) -> str:
    return f"Заметка редактора от {long_russian_date(note.date)}: {note.text}"


def _shown_record(group: HolderGroup, track_record: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    if track_record is None:
        return None
    record: Mapping[str, Any] | None = track_record["groups"].get(group.name)
    if record is None or record["refused"] + record["answered"] < MIN_COUNTED_REQUESTS:
        return None
    return record


def rights_holder_line(
    publisher: Any,
    rules: HolderRules | None,
    track_record: Mapping[str, Any] | None,
    notes: Mapping[str, Sequence[Note]],
) -> str:
    """The «Правообладатель и [издательство]» line for a Candidate's *publisher*; "" when it has nothing to say.

    Per group the publisher names: the group's record when it has at least
    :data:`MIN_COUNTED_REQUESTS` counted requests, then each of the editor's
    notes in effect for it (*notes*, by group name, in the order added). The
    date of the Housedb pull closes the line when a record is shown.
    """
    if rules is None:
        return ""
    parts: list[str] = []
    shown_record = False
    for group in rules.groups_for_publisher(publisher):
        record = _shown_record(group, track_record)
        if record is not None and track_record is not None:
            parts.append(_record_text(group.name, record, str(track_record["since"])))
            shown_record = True
        parts.extend(_note_text(note) for note in notes.get(group.name, ()))
    if shown_record and track_record is not None:
        parts.append(f"Данные [внутренняя база] на {long_russian_date(str(track_record['pulled_at'])[:10])}.")
    return " ".join(parts)


def rights_holder_record_of(row: Mapping[str, Any]) -> str:
    """The line the renderer put on *row*, or ""."""
    value = row.get(ROW_FIELD)
    return value.strip() if isinstance(value, str) else ""

"""Consume pending editor rows without dropping rows staged meanwhile (#1214).

Every writer of the pending editor rows except their two consumers only
appends: ``record-feedback``, ``record-feedback-batch`` and
``ingest-feedback`` add rows at the end. The consumers, feedback finalization
and the full pipeline, read the rows, work for a while, and then take off the
rows they read. A row appended in between is not theirs to take: they write
the remainder, never an empty list.

The rows read are therefore a prefix of the rows pending when the consumer
writes. When they are not, the pending rows were rewritten underneath (an
identity correction rekeys them, for example); which rows were consumed can
then not be told, so the consumer refuses. The error class says what the
consumer had already written when it found out: nothing at all, or the
history and report files of a write that needs recovery.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from autoscout.state_store import Collection
from autoscout.state_store import StateStore
from autoscout.state_store import StateStoreError


class PendingRowsRewritten(StateStoreError):
    """The pending editor rows a consumer read are no longer the first pending rows.

    Raised as this class only where the consumer has written nothing yet. Each
    subclass names what was already written where it is raised; its
    ``consequence`` ends the message the operator reads.
    """

    consequence = "nothing was written; run the command again"


class PendingRowsRewrittenBeforePublishing(PendingRowsRewritten):
    """The full pipeline found the rows rewritten after collecting its sources, before it published anything."""

    consequence = "the run published no report and saved no candidates or editor rows; run it again"


class PendingRowsRewrittenAfterApplying(PendingRowsRewritten):
    """Feedback finalization found the rows rewritten after it wrote Candidate History and the run's files."""

    consequence = (
        "Candidate History and this run's report files already hold the applied decisions, but the pending "
        "rows were neither archived nor cleared and the weekly report stays marked in progress; "
        "this needs recovery, not a plain re-run"
    )


class PendingRowsRewrittenAfterPublishing(PendingRowsRewritten):
    """The full pipeline found the rows rewritten when saving its state, after it published its report files."""

    consequence = (
        "this run's report files were written but its state was not saved, and the weekly report stays "
        "marked in progress; this needs recovery, not a plain re-run"
    )


def pending_rows_after_consuming(
    store: StateStore,
    consumed: Sequence[dict[str, Any]],
    refusal: type[PendingRowsRewritten] = PendingRowsRewritten,
) -> list[Any]:
    """The pending rows left once *consumed* are taken off, read from *store* now.

    Called inside the State Store transaction that writes the result, so no
    row can be appended between this read and that write; called outside one
    it is an early check, which that transaction repeats. Raises *refusal*,
    the class that says what the caller already wrote, when *consumed* is not
    a prefix of the pending rows; the transaction itself has written nothing
    yet at that point.
    """
    current = store.read(Collection.PENDING_EDITOR_ROWS)
    if not isinstance(current, list):
        current = []
    consumed_rows = list(consumed)
    if current[: len(consumed_rows)] != consumed_rows:
        raise refusal(
            f"the pending editor rows changed while {len(consumed_rows)} of them were being applied: "
            f"they are no longer the first pending rows; {refusal.consequence}"
        )
    return current[len(consumed_rows) :]

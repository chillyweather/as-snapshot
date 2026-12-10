"""Whether a night's stage stopped at its time budget, read from the night's workflow log (#1369).

A Night Replay runs on the night's virtual time, but the tape does not hold
every second the night spent: a stage whose budget ran out on the night can
go on in the replay and ask a question the night never asked. The replay then
asks this module whether the night's workflow log says the stage stopped at
a time budget; if so, the night is not replayable, naming the stage, rather
than a Tape Miss.

Each stage records such a stop its own way, read here from its code:

- a positive count of what the stage clock never reached
  (:data:`BUDGET_STOP_COUNTS`): ``budget_exhausted`` (ISBN, original-edition,
  work-age and Russian-edition completion; and, under
  ``unavailable_reason_counts``, the editorial-fit scores), ``not_attempted``,
  ``not_attempted_budget`` and ``deferred_budget`` (description enrichment and
  adjudication), ``not_attempted_stage_budget`` (PM loglines),
  ``unfinished_items`` and ``unfinished_count`` (extraction);
- a reason text (:data:`BUDGET_STOP_TEXT`): capture's ``capture budget
  exhausted after ...`` and ``capture per-source bound exhausted after ...``,
  extraction's ``budget_exhausted``, ``portfolio_budget_exhausted``,
  ``segment_boundary_unfinished``, ``portfolio_capacity_stop`` and
  ``execution_safety_stop``, a pass's ``..._time_budget``, a skipped stage's
  ``run_time_limit``, ``not_attempted_stage_budget`` and
  ``candidate_budget_exhausted``;
- the Housedb catalogue's ``stopped: "deadline"``.

A configured size (``runtime_budget_seconds``, ``stage_budget_seconds``) is
never a stop, nor is a zero count. Two keys have another cause beside the
clock: the editorial-fit backlog's ``not_attempted`` also counts calls a
terminal failure stopped, and extraction's ``unfinished_items`` counts a
source's execution ceiling, which is a time ceiling too. Both count as a stop:
a failure that stopped the night is an answer on the tape, so the replay
stops at it too and never gets here. ``stopped_by`` of the editorial-fit
scores names such a terminal failure, never the budget, and is not read; nor
are the request ceilings ``over_ceiling`` and ``ceiling_reached``, which count
requests, not time.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# The night's own workflow log, read beside the compared artifacts of a taped night.
WORKFLOW_LOG = "workflow-log.json"
# The keys whose positive count is work the stage clock never reached.
BUDGET_STOP_COUNTS = frozenset(
    {
        "budget_exhausted",
        "not_attempted",
        "not_attempted_budget",
        "deferred_budget",
        "not_attempted_stage_budget",
        "unfinished_items",
        "unfinished_count",
    }
)
# The reason texts that name a stop at a time budget, a deadline or a time ceiling.
BUDGET_STOP_TEXT = re.compile(
    r"budget exhausted after|bound exhausted after|budget_exhausted$|^not_attempted_stage_budget$|_time_budget$"
    r"|^run_time_limit$|^segment_boundary_unfinished$|^portfolio_capacity_stop$|^execution_safety_stop$"
)
# Keys whose text value says the stage stopped at its deadline: the Housedb catalogue's.
_STOPPED_FIELDS = {"stopped": frozenset({"deadline"})}


def night_log(night_files: Path) -> list[dict[str, Any]]:
    """The entries of the workflow log the night published; empty when it published none or it cannot be read."""
    try:
        log = json.loads((night_files / WORKFLOW_LOG).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = log.get("entries", []) if isinstance(log, dict) else log
    return [entry for entry in entries if isinstance(entry, dict)] if isinstance(entries, list) else []


def logged_in_stage(stage: str, checkpoints: Iterable[Any]) -> frozenset[str]:
    """The log entry stages whose questions the replay asks in the announced *stage*.

    The tape's checkpoints hold, in order, each stage the night announced and
    each log entry it wrote (``"<stage> <status>"``). A log entry of a stage
    never announced (``codex-main``, ``kirkus-capture``, the editorial-fit
    scores) belongs to the announced stage it was written in. A tape without
    checkpoints falls back on the stage's name and its parts (``codex-main``).
    """
    labels = [str(item[0]) for item in checkpoints if isinstance(item, list | tuple) and item]
    announced = {label for label in labels if " " not in label}
    if not announced:
        return frozenset({stage})
    current, found = "", {stage}
    for label in labels:
        name = label.split(" ", 1)[0]
        if " " not in label:
            current = name
        elif current == stage and name not in announced:
            found.add(name)
    return frozenset(found)


def stopped_at_budget(entries: Sequence[Mapping[str, Any]], stages: Iterable[str]) -> bool:
    """Whether a log entry of one of *stages*, or of a part of one (``codex-main``), records a time-budget stop."""
    names = frozenset(stages)
    return any(
        _stopped({key: value for key, value in entry.items() if key != "stage"})
        for entry in entries
        if (name := str(entry.get("stage", ""))) in names or any(name.startswith(f"{stage}-") for stage in names)
    )


def _stopped(value: Any) -> bool:
    """Whether *value*, a log entry without its stage name, records a time-budget stop at any depth."""
    return any(_stop(key, item) for key, item in _items(value))


def _stop(key: str, value: Any) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int | float):
        return key in BUDGET_STOP_COUNTS and value > 0
    if isinstance(value, str):
        return value in _STOPPED_FIELDS.get(key, ()) or bool(BUDGET_STOP_TEXT.search(value))
    return False


def _items(value: Any, key: str = "") -> Iterator[tuple[str, Any]]:
    """Every scalar in *value* with the key it is under; a list's items keep the list's key."""
    if isinstance(value, Mapping):
        for name, item in value.items():
            yield from _items(item, str(name))
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _items(item, key)
    else:
        yield key, value


__all__ = [
    "BUDGET_STOP_COUNTS",
    "BUDGET_STOP_TEXT",
    "WORKFLOW_LOG",
    "logged_in_stage",
    "night_log",
    "stopped_at_budget",
]

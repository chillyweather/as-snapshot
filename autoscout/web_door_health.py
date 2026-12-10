"""The Web Door's counts in the weekly run's workflow log, and what run health says about them (#1391).

The run logs one ``web-door`` entry before its health check: per Host Policy
entry, how many requests the run's process sent and the smallest gap between
two of them (``web_door.request_counts``), the table's ``min_delay_seconds``
and, when the entry's files across processes were unusable, a short code of
why. Only the run's own process is counted: the scheduled Kirkus pass and
Amazon list pass run as processes of their own before the run and are not in
it. A Night Replay logs no entry.

Run health reads the entry of the latest attempt and names each entry whose
smallest gap was below the table's delay, with both numbers, and each entry
whose files were unusable. Gaps and the delay are logged and compared in
whole milliseconds, each rounded down (:func:`_seconds`): a gap at or above the
delay never reads as below it, and a shortfall smaller than the millisecond
that holds the delay is not named. A gap within the run's process is compared
exactly, in those milliseconds. A gap measured after another process's request is measured on the
wall clock, which NTP may slew while the pause is kept on the monotonic clock;
it is named only when it is more than :data:`WALL_CLOCK_TOLERANCE_SECONDS`
below the delay.

It is a developer diagnostic: it never stops a run, never changes run
health's exit status or the run's outcome, and never reaches the editor's
summary. A log from before #1391 has no entry and gives no lines; an entry
that cannot be read is named as unreadable.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

STAGE_NAME = "web-door"
# NTP slews the wall clock by at most 500 ppm, 45 ms over Amazon's 90 s pause: 0.1 s covers that with room,
# and is far below any delay in the table that matters (the smallest non-zero one is 1 s).
WALL_CLOCK_TOLERANCE_SECONDS = 0.1
# A gap and a delay are logged in milliseconds, each rounded down the same way, so rounding never makes a
# gap at or above the delay read as below it.
_PLACES = 3
_SCALE = 1000
# Bounds of what run health reads as a number of seconds (a day, as the files across processes bound a delay)
# and a count of requests; anything beyond is unreadable, never printed.
_MAX_SECONDS = 86_400.0
_MAX_REQUESTS = 1_000_000_000

_IN_PROCESS = "smallest_gap_in_process_seconds"
_AFTER_ANOTHER = "smallest_gap_after_another_process_seconds"
_SMALLEST = "smallest_gap_seconds"
_SAFE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_SAFE_CODE = re.compile(r"[A-Za-z0-9_]{1,32}")


def _seconds(value: float | None) -> float | None:
    """*value* in whole milliseconds, rounded down; the one rounding for gaps and the delay."""
    if value is None:
        return None
    # Rounded to a millionth first, so a binary fraction just under a whole millisecond (2.251 * 1000) keeps it.
    return math.floor(round(float(value) * _SCALE, 6)) / _SCALE


def log_detail(counts: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The ``web-door`` entry's detail for *counts* (``web_door.request_counts``): ids, integers, seconds, codes.

    No URL, host name or path: an entry is named by its Host Policy id, and an
    unusable directory by an error number's name only.
    """
    entries: dict[str, Any] = {}
    for entry_id in sorted(counts):
        value = counts[entry_id]
        if not _SAFE_NAME.fullmatch(entry_id):
            continue
        code = value.get("unusable_files")
        entries[entry_id] = {
            "requests": int(value.get("requests", 0)),
            _SMALLEST: _seconds(value.get(_SMALLEST)),
            _IN_PROCESS: _seconds(value.get(_IN_PROCESS)),
            _AFTER_ANOTHER: _seconds(value.get(_AFTER_ANOTHER)),
            "min_delay_seconds": _seconds(float(value.get("min_delay_seconds", 0.0))),
            "has_cap": bool(value.get("has_cap")),
            "unusable_files": None if code is None else (str(code) if _SAFE_CODE.fullmatch(str(code)) else "unknown"),
        }
    return {"entries": entries}


# ── Run health ────────────────────────────────────────────────────────────


def last_entry(output_dir: Path) -> Mapping[str, Any] | None:
    """The ``web-door`` entry of the latest attempt's log; ``None`` when there is none."""
    from autoscout.russian_edition_health import latest_attempt_entry

    return latest_attempt_entry(output_dir, STAGE_NAME)


def _number(value: Any) -> float:
    """*value* as seconds in whole milliseconds; raises ``ValueError`` unless it is a number from 0 to a day.

    The bounds are compared before any conversion: a huge integer is refused without overflowing.
    """
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= _MAX_SECONDS:
        raise ValueError("not a number of seconds")
    seconds = _seconds(float(value))
    assert seconds is not None
    return seconds


def _gap(value: Any) -> float | None:
    return None if value is None else _number(value)


def _shown(seconds: float) -> str:
    return f"{seconds:.{_PLACES}f}".rstrip("0").rstrip(".")


def _entry_lines(entry_id: str, value: Any) -> list[str]:
    """Run health's lines for one entry; raises ``ValueError`` (or ``TypeError``) when it cannot be read."""
    if not isinstance(value, Mapping):
        raise ValueError("not an object")
    requests = value["requests"]
    if isinstance(requests, bool) or not isinstance(requests, int) or not 0 <= requests <= _MAX_REQUESTS:
        raise ValueError("requests is not a count")
    delay = _number(value["min_delay_seconds"])
    smallest, in_process, after_another = (_gap(value.get(key)) for key in (_SMALLEST, _IN_PROCESS, _AFTER_ANOTHER))
    has_cap = value.get("has_cap", False)
    unusable = value.get("unusable_files")
    if not isinstance(has_cap, bool) or (
        unusable is not None and not (isinstance(unusable, str) and _SAFE_CODE.fullmatch(unusable))
    ):
        raise ValueError("an odd flag")
    lines = [
        f"web_door_requests={entry_id}|{requests}|{'none' if smallest is None else _shown(smallest)}|{_shown(delay)}"
    ]
    if in_process is not None and in_process < delay:
        lines.append(f"web_door_gap_below_delay={entry_id}|{_shown(in_process)}|{_shown(delay)}|in_process")
    if after_another is not None and after_another < delay - WALL_CLOCK_TOLERANCE_SECONDS:
        lines.append(
            f"web_door_gap_below_delay={entry_id}|{_shown(after_another)}|{_shown(delay)}|after_another_process"
        )
    if unusable is not None:
        effect = "refused" if has_cap else "paced_in_process"
        lines.append(f"web_door_files_unusable={entry_id}|{unusable}|{effect}")
    return lines


def health_lines(entry: Mapping[str, Any] | None) -> list[str]:
    """The ``key=value`` lines run health prints for the run's ``web-door`` entry; none without one.

    Never raises: an entry it cannot read is named ``web_door_entry_unreadable``
    and a detail it cannot read gives ``web_door_counts=unreadable``.
    """
    if entry is None:
        return []
    try:
        return _lines(entry)
    except Exception:  # whatever the log holds, run health goes on
        return ["web_door_counts=unreadable"]


def _lines(entry: Mapping[str, Any]) -> list[str]:
    detail = entry.get("detail")
    if isinstance(detail, Mapping) and detail.get("status") == "not_recorded":
        return ["web_door_counts=not_recorded"]
    entries = detail.get("entries") if isinstance(detail, Mapping) else None
    if not isinstance(entries, Mapping):
        return ["web_door_counts=unreadable"]
    lines: list[str] = []
    for entry_id in sorted(entries, key=str):
        named = entry_id if isinstance(entry_id, str) and _SAFE_NAME.fullmatch(entry_id) else None
        if named is None:
            lines.append("web_door_entry_unreadable=(unnamed)")
            continue
        try:
            lines.extend(_entry_lines(named, entries[entry_id]))
        except Exception:  # any entry it cannot read is named, and the others are still read
            lines.append(f"web_door_entry_unreadable={named}")
    return lines


__all__ = [
    "STAGE_NAME",
    "WALL_CLOCK_TOLERANCE_SECONDS",
    "health_lines",
    "last_entry",
    "log_detail",
]

"""The nightly schedule of the run server (#1065, #1057, #1160).

The times are Asia/Jerusalem. The run starts at 01:00 so that, once it moves to
OpenCode Go (a separate change of configs/codex-model-pin.json), it ends
before that provider's weekday price window opens at 01:00 UTC; the second attempt
keeps its two hours after the run; the Kirkus pass falls on the run's date.
"""

from __future__ import annotations

import re
from pathlib import Path

from autoscout.runtime_budget import KIRKUS_PASS_RUNTIME_BUDGET_SECONDS

DEPLOY = Path(__file__).resolve().parent.parent / "deploy" / "server"
ZONE = "Asia/Jerusalem"


def _on_calendar(timer: str) -> str:
    values = [
        line.partition("=")[2].strip()
        for line in (DEPLOY / timer).read_text(encoding="utf-8").splitlines()
        if line.strip().startswith("OnCalendar=")
    ]
    assert len(values) == 1, values
    return values[0]


def _minutes(timer: str) -> int:
    """The timer's daily start, in minutes after local midnight in Jerusalem."""
    match = re.fullmatch(rf"\*-\*-\* (\d\d):(\d\d) {ZONE}", _on_calendar(timer))
    assert match, _on_calendar(timer)
    return int(match[1]) * 60 + int(match[2])


def test_the_three_timers_start_at_the_times_of_1065():
    # A deliberate tripwire: moving a timer is a decision recorded in ADR 0022.
    assert _on_calendar("autoscout-kirkus.timer") == f"*-*-* 00:05 {ZONE}"
    assert _on_calendar("autoscout-run.timer") == f"*-*-* 01:00 {ZONE}"
    assert _on_calendar("autoscout-run-retry.timer") == f"*-*-* 03:00 {ZONE}"


def test_the_kirkus_pass_shares_the_runs_date_and_ends_its_allowance_before_the_run():
    kirkus, run = _minutes("autoscout-kirkus.timer"), _minutes("autoscout-run.timer")
    # Both are minutes after the same local midnight, so the pass comes first on the run's own date (#1057).
    assert 0 <= kirkus < run
    assert run - kirkus >= KIRKUS_PASS_RUNTIME_BUDGET_SECONDS / 60


def test_the_second_attempt_keeps_its_two_hours_after_the_run():
    assert _minutes("autoscout-run-retry.timer") - _minutes("autoscout-run.timer") == 120


def test_the_wrappers_earlier_night_boundary_is_the_retry_timers_time():
    wrapper = (DEPLOY / "autoscout-scheduled-run").read_text(encoding="utf-8")
    values = re.findall(r"^RETRY_NOT_BEFORE=(\d\d)(\d\d)$", wrapper, flags=re.MULTILINE)
    assert len(values) == 1, values
    hours, minutes = values[0]
    assert int(hours) * 60 + int(minutes) == _minutes("autoscout-run-retry.timer")

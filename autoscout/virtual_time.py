"""Virtual time in a Night Replay: the night's elapsed time, never the replay's own (#1369).

A replay answers every question in no time, so a stage that measured its
budget on the night would never run out of it in a replay, and would ask
questions the night never asked. The replay installs a :class:`VirtualClock`
as the run's clock (:mod:`autoscout.elapsed_time`), and the clock tells each
thread the time the night had reached at the same point:

- **Answers.** When a thread is given an answer (a model call, a web
  request), its clock moves forward to the time that answer ended on the
  night, measured from the start of the night's tape (the request's
  ``sent_at`` plus its ``seconds``). A web request moves it to the time its
  headers came, then to the time its body ended.
- **Checkpoints.** The tape keeps the time the night reached each stage
  announcement and each workflow log entry (``checkpoints`` in the
  manifest). When the replay reaches the same point, the clock of every
  thread moves forward to that time at least: so a stage's budget starts
  where it started on the night, and the time the night spent between two
  answers is not lost at a stage boundary.
- **Sleeps.** A pacing pause or a retry back-off moves the sleeping thread's
  clock on by the time asked, and waits for nothing.

The clock never moves backward, and each thread has its own: a thread's
clock is the latest of the checkpoint the run last passed and what that
thread itself was answered or slept. So the clock of a thread is never ahead
of the time the night had at the same point of that thread's work, whatever
order the replay's threads run in: an answer another thread was given (the
Kirkus pass beside capture, the extraction workers beside each other) never
moves it, and parallel waits are never added up. A clock behind the night
can only make a stage ask more than the night asked, never less; a question
more is a Tape Miss the replay sees, where a question less would be a
silent difference.
"""

from __future__ import annotations

import math
import threading
from collections import deque
from collections.abc import Iterable
from collections.abc import Mapping
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

# The manifest's list of the points the night reached, each with its seconds since the tape's start.
CHECKPOINTS_FIELD = "checkpoints"


def checkpoint_label(stage: str, status: str | None = None) -> str:
    """The name of a checkpoint: a stage announced, or with *status* a stage logged."""
    return str(stage) if status is None else f"{stage} {status}"


class VirtualClock:
    """The clock of one replay; thread-safe. See the module's description.

    *started_at* is when the night's tape started (its manifest's
    ``started_at``), the zero of the replay's clock; *checkpoints* are the
    points the night reached, each with its seconds since then, in order.
    """

    def __init__(self, started_at: datetime | None, checkpoints: Iterable[tuple[str, float]] = ()) -> None:
        self._started_at = started_at
        self._lock = threading.Lock()
        self._marks: dict[str, deque[float]] = {}
        for label, seconds in checkpoints:
            self._marks.setdefault(label, deque()).append(seconds)
        self._floor = 0.0
        self._local = threading.local()
        self._slept = 0.0

    @classmethod
    def of_manifest(cls, manifest: Mapping[str, Any]) -> VirtualClock:
        """The clock of the night whose tape has *manifest*; a tape without checkpoints moves by its answers only."""
        started_at: datetime | None
        try:
            started_at = datetime.fromisoformat(str(manifest.get("started_at")))
        except ValueError:
            started_at = None
        if started_at is not None and started_at.tzinfo is None:
            started_at = None
        return cls(started_at, _checkpoints(manifest.get(CHECKPOINTS_FIELD)))

    # The run's clock (autoscout.elapsed_time.ElapsedClock).

    def monotonic(self) -> float:
        """The calling thread's time: seconds since the night's tape started."""
        with self._lock:
            floor = self._floor
        return max(floor, getattr(self._local, "now", 0.0))

    def sleep(self, seconds: float) -> None:
        """Move the calling thread's clock on by *seconds*, without waiting."""
        try:
            wait = float(seconds)
        except (TypeError, ValueError):
            return
        if not math.isfinite(wait) or wait <= 0:
            return
        self._local.now = self.monotonic() + wait
        with self._lock:
            self._slept += wait

    def utc_now(self) -> datetime:
        """The time of day the night had reached on the calling thread."""
        started_at = self._started_at or datetime(1970, 1, 1, tzinfo=UTC)
        return started_at + timedelta(seconds=self.monotonic())

    def passed(self, label: str) -> None:
        """The replay reached the point *label*: every thread's clock moves to when the night reached it."""
        with self._lock:
            marks = self._marks.get(label)
            if marks:
                self._floor = max(self._floor, marks.popleft())

    # The replay's answers.

    def answered(self, sent_at: datetime, seconds: float) -> None:
        """The calling thread got an answer sent at *sent_at* that ended *seconds* later on the night."""
        if self._started_at is None:
            return
        try:
            ended = (sent_at - self._started_at).total_seconds() + float(seconds)
        except (TypeError, ValueError):
            return
        if math.isfinite(ended) and ended > self.monotonic():
            self._local.now = ended

    @property
    def slept(self) -> float:
        """The seconds every thread together slept on this clock, none of them waited."""
        with self._lock:
            return self._slept


def _checkpoints(value: Any) -> list[tuple[str, float]]:
    """The checkpoints a manifest holds, each a label and a number of seconds; anything else is left out."""
    if not isinstance(value, list):
        return []
    kept = []
    for item in value:
        if (
            isinstance(item, list | tuple)
            and len(item) == 2
            and isinstance(item[0], str)
            and isinstance(item[1], int | float)
            and not isinstance(item[1], bool)
            and math.isfinite(item[1])
        ):
            kept.append((item[0], float(item[1])))
    return kept


__all__ = ["CHECKPOINTS_FIELD", "VirtualClock", "checkpoint_label"]

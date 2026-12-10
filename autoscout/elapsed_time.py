"""The elapsed time a weekly run measures and waits with; virtual in a Night Replay (#1369).

A run measures its stage budgets and deadlines on a monotonic clock and
waits out pacing and retry back-offs with a sleep. The stages that do so in
a way a replay must reproduce take this module's :func:`monotonic` and
:func:`sleep` as their default clock, and the Run Tape recorder takes
:func:`utc_now` and :func:`monotonic` for the times it keeps.

Outside a replay these are the system's ``time.monotonic``, ``time.sleep``
and ``datetime.now(UTC)``, looked up when called: nothing changes for a
night, recorded or not. A Night Replay installs its own clock for the whole
process while the night runs (:func:`installed`), so the replay's stages
measure the night's elapsed time and never wait (:mod:`autoscout.virtual_time`).

:func:`passed` names a point the run reached (a stage announced, a stage
logged); a replay's clock moves to the time the night reached the same point.
Outside a replay it does nothing.

Only one clock is installed at a time, as only one replay runs in a process.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator
from datetime import UTC
from datetime import datetime
from typing import Protocol


class ElapsedClock(Protocol):
    """A clock a replay installs in place of the system's; every method is thread-safe."""

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...

    def utc_now(self) -> datetime: ...

    def passed(self, label: str) -> None: ...


_LOCK = threading.Lock()
# Read without the lock on every call: one reference, replaced whole.
_INSTALLED: ElapsedClock | None = None


def monotonic() -> float:
    """Seconds on the run's monotonic clock: the system's, or the installed clock's."""
    clock = _INSTALLED
    return time.monotonic() if clock is None else clock.monotonic()


def sleep(seconds: float) -> None:
    """Wait *seconds* on the run's clock: really, or by moving the installed clock on without waiting."""
    clock = _INSTALLED
    if clock is None:
        time.sleep(seconds)
    else:
        clock.sleep(seconds)


def utc_now() -> datetime:
    """The time of day in UTC: the system's, or the installed clock's."""
    clock = _INSTALLED
    return datetime.now(UTC) if clock is None else clock.utc_now()


def passed(label: str) -> None:
    """Note that the run reached the point *label*; only an installed clock does anything with it."""
    clock = _INSTALLED
    if clock is not None:
        clock.passed(label)


def current() -> ElapsedClock | None:
    """The installed clock, ``None`` outside a replay."""
    return _INSTALLED


@contextlib.contextmanager
def installed(clock: ElapsedClock) -> Iterator[ElapsedClock]:
    """Make *clock* the run's clock for the whole process until the block ends."""
    global _INSTALLED
    with _LOCK:
        if _INSTALLED is not None:
            raise RuntimeError("an elapsed-time clock is already installed in this process")
        _INSTALLED = clock
    try:
        yield clock
    finally:
        with _LOCK:
            _INSTALLED = None


__all__ = ["ElapsedClock", "current", "installed", "monotonic", "passed", "sleep", "utc_now"]

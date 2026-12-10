"""A host-pacing clock that a test's fake pause moves (#1389).

The Web Door keeps a Host Policy entry's minimum delay since the previous
request to the entry finished, measured on ``host_pacing.clock``. In
production a collector that has just paused its own declared delay has
nothing more to wait: the pause took that long. A test that replaces the pause
with a recorder but leaves the real clock running is an inconsistent fake: no
time passed, so the door waits again. Here a fake pause moves the pacing clock
by exactly what it was asked, so the door computes what it computes in
production and only the waiting is gone.

The ``pacing_clock`` fixture (``tests/conftest.py``) installs a
:class:`PacingClock`; :class:`Pauses` and :func:`moving_pause` are the fake
pauses that move it.
"""

from __future__ import annotations

import pytest

from autoscout import host_pacing


class PacingClock:
    """``host_pacing.clock`` for one test: it moves only when a fake pause moves it."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def install(monkeypatch: pytest.MonkeyPatch) -> PacingClock:
    """Replace ``host_pacing.clock`` with a fresh :class:`PacingClock` for the test."""
    clock = PacingClock()
    monkeypatch.setattr(host_pacing, "clock", clock)
    return clock


def _installed() -> PacingClock:
    clock = host_pacing.clock
    if not isinstance(clock, PacingClock):
        raise AssertionError("a fake pause that moves the pacing clock needs the pacing_clock fixture")
    return clock


class Pauses(list[float]):
    """The pauses a fake pause recorded; its ``append``, passed as the pause, also moves the installed clock.

    Without a :class:`PacingClock` installed it only records, as a plain list
    does: a test that asserts the pauses installs one.
    """

    def append(self, seconds: float) -> None:
        super().append(seconds)
        clock = host_pacing.clock
        if isinstance(clock, PacingClock):
            clock.advance(seconds)


def moving_pause(seconds: float) -> None:
    """A fake pause that records nothing and moves the installed clock, where a test waited with a no-op."""
    _installed().advance(seconds)


__all__ = ["PacingClock", "Pauses", "install", "moving_pause"]

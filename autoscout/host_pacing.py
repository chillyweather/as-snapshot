"""One pause between any two requests to one host, across the collectors of a process (Issue #1316).

This is the Web Door's implementation (``autoscout/web_door.py``), not a
module collectors call: only the door imports it, and the gate's stake
(``tests/test_web_door_stake.py``) fails a module that does (#1389). A
collector paces through the door: ``web_door.admit`` for a request it opens
with the admission, ``web_door.send`` for one request, ``web_door.lease`` for a
page run. What follows is the meaning the door keeps.

A site that asks for a crawl delay asks it of AutoScout as a whole, not of
each collector. The weekly run starts the Kirkus Coming Soon pass on a
thread beside source capture, and capture may read the Kirkus best-of page
run at the same time, so each collector's own pause is not enough: their
requests to www.kirkusreviews.com could land seconds apart.

Every request a pacing collector sends is paced with the delay its own
declaration asks for and a token naming its run. Requests
to one host are then sent one at a time. A collector keeps its own pause
between two of its own requests, as before; when the previous request to the
host was another run's, the request starts only once the larger of the two
declared delays has passed since that request finished.

A page run takes the host for the whole run (``host_lease``). Interleaved
with another collector, each of its pages would wait that collector's
request and the larger delay too, and a run of a dozen pages would outgrow
the capture allowance it is given (Issue #1316). So while a run holds the
host, its own requests keep only its own pause, and every other collector's
request to the host waits until the run has finished or failed, then the
larger delay from the run's last request.

Every wait, for the host or for the pause, is waited with the caller's own
*wait*: a wait for the host is a series of ``HOST_POLL_SECONDS`` waits, so
a caller that must stop at a deadline or on a stop request keeps doing so
while it waits, and its request is then never sent.

A caller's *wait* need not really sleep: in a Night Replay it only moves the
thread's virtual clock (#1369). So that such a wait cannot spin through
thousands of polls while another thread's request is still in flight, each
poll of a held host also takes at least ``HOST_POLL_REAL_SECONDS`` of real
time, ended early when the host is released (#1392). A wait that really
sleeps a poll's length adds nothing, and what *wait* is asked is unchanged.

A lease may bound its handoff (*request_allowance_seconds*): the wait for
another run's request in flight and the larger declared delay after it may
last at most one request allowance plus that delay. A handoff that would
last longer raises ``HostHandoffError`` and the lease never starts, so a
page run that cannot have its host fails by name instead of waiting into
the time its own requests were given (Issue #1316).

This gate holds for one process. For a host with a Host Policy entry the
door adds the processes of one machine, such as a weekly run and a
hand-started ``./scripts/collect-kirkus`` (``autoscout/cross_process_pacing.py``,
#1391); an unknown host stays paced within its process.

The Web Door (#1388) paces through this gate keyed by its Host Policy entry
rather than by host name (``paced_key``, ``lease_key``), so every Amazon site
is one queue; an unknown host is keyed by its name, as ``paced_request`` and
``host_lease`` key it. It adds a floor: the
entry's minimum delay since the previous request to the key finished,
whoever sent it, the same run included. An *exclusive* request also waits
while any other request to the key is in flight, the same owner's included,
so a run's worker threads send one at a time. Without a floor and without
*exclusive* the keyed entries behave exactly as ``paced_request`` and
``host_lease`` do.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import AbstractContextManager
from contextlib import contextmanager
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from autoscout import elapsed_time

# How long one wait for a host another run holds lasts before it looks again.
HOST_POLL_SECONDS = 1.0
# The least real time one poll of a held host takes, however fast the caller's wait returned (#1392):
# a replay's wait moves only a virtual clock, and without this a poll would spin while the holder's
# request, a real one on the replay's machine, is still running. Short, so a poll that ends with the
# release costs nothing, and ended at once by the release.
HOST_POLL_REAL_SECONDS = 0.05


class HostHandoffError(RuntimeError):
    """A lease that could not have its host within its bounded handoff; no request was sent."""


@dataclass
class _HostState:
    # The run that holds the host, for one request or for a whole page run; ``None`` when free.
    holder: object | None = None
    # How many requests and leases of the holder are open, so a request inside a lease keeps it.
    holds: int = 0
    # The delay the holder declared, so a bounded handoff knows how long the holder's pause may last.
    holder_delay_seconds: float = 0.0
    last_finished: float | None = None
    last_delay_seconds: float = 0.0
    # The run that sent the previous request; its own pause already spaces its next one.
    last_owner: object | None = None
    # Whether an exclusive request (the Web Door's, to a Host Policy entry) is in flight.
    exclusive_in_flight: bool = False


# Guards every host's state; nothing waits while holding it, except a poll's rest on _RELEASED.
_LOCK = threading.Lock()
# Notified whenever a host is released, so a poll's real rest ends as soon as the host may be free.
_RELEASED = threading.Condition(_LOCK)
_HOSTS: dict[str, _HostState] = {}


def clock() -> float:
    """The monotonic clock the gate measures with: the run's (#1369); a test replaces it on this module."""
    return elapsed_time.monotonic()


def host_key(url: str) -> str:
    """Return the host a request to *url* goes to, without case."""
    return (urlsplit(url).hostname or "").casefold()


def _state(host: str) -> _HostState:
    with _LOCK:
        return _HOSTS.setdefault(host, _HostState())


@dataclass(frozen=True)
class _Handoff:
    """How long a lease may wait for its host: one request allowance plus the larger declared delay."""

    host: str
    started: float
    request_allowance_seconds: float
    delay_seconds: float

    def remaining(self, other_delay_seconds: float) -> float:
        bound = self.request_allowance_seconds + max(self.delay_seconds, other_delay_seconds)
        return self.started + bound - clock()

    def refused(self) -> HostHandoffError:
        bound = f"{self.request_allowance_seconds:g} s request allowance and the larger declared delay"
        return HostHandoffError(f"{self.host} was not free within one {bound}")


def _claim(
    state: _HostState,
    owner: object,
    delay_seconds: float,
    wait: Callable[[float], None],
    handoff: _Handoff | None,
    exclusive: bool = False,
) -> None:
    """Take the host for *owner*, waiting with *wait* while another run holds it.

    An *exclusive* claim also waits while an exclusive request is in flight,
    whoever sent it. With a *handoff*, raises ``HostHandoffError`` instead of
    waiting past it.
    """
    while True:
        with _LOCK:
            if _free(state, owner, exclusive):
                state.exclusive_in_flight = state.exclusive_in_flight or exclusive
                if state.holder is None:
                    state.holder_delay_seconds = delay_seconds
                state.holder = owner
                state.holds += 1
                return
            holder_delay = state.holder_delay_seconds
        poll_started = time.monotonic()
        if handoff is None:
            wait(HOST_POLL_SECONDS)
        else:
            remaining = handoff.remaining(holder_delay)
            if remaining <= 0:
                raise handoff.refused()
            wait(min(HOST_POLL_SECONDS, remaining))
        _rest(state, owner, exclusive, poll_started)


def _free(state: _HostState, owner: object, exclusive: bool) -> bool:
    """Whether *owner* may take the host now; under ``_LOCK``."""
    busy = exclusive and state.exclusive_in_flight
    return (state.holder is None or state.holder is owner) and not busy


def _rest(state: _HostState, owner: object, exclusive: bool, poll_started: float) -> None:
    """Make the poll that started at *poll_started* (real time) last ``HOST_POLL_REAL_SECONDS``, or until the host is free.

    A release of another host wakes the rest too; it then goes back to
    waiting for what is left of the poll, so only this host's release ends
    it early.
    """
    ends = poll_started + HOST_POLL_REAL_SECONDS
    with _RELEASED:
        while not _free(state, owner, exclusive):
            left = ends - time.monotonic()
            if left <= 0:
                return
            _RELEASED.wait(left)


def _release(state: _HostState, exclusive: bool = False) -> None:
    with _LOCK:
        if exclusive:
            state.exclusive_in_flight = False
        state.holds -= 1
        if not state.holds:
            state.holder = None
        _RELEASED.notify_all()


def _pause_after_another_run(
    state: _HostState,
    delay_seconds: float,
    owner: object,
    wait: Callable[[float], None],
    handoff: _Handoff | None,
    floor_seconds: float = 0.0,
) -> None:
    """Wait the larger declared delay since another run's last request to the host, if it sent the last one.

    A *floor_seconds* is waited since the last request whoever sent it; the
    wait is the larger of the two. With a *handoff*, raises
    ``HostHandoffError`` when the pause would outlast it.
    """
    with _LOCK:
        last_finished, last_delay, last_owner = state.last_finished, state.last_delay_seconds, state.last_owner
    if last_finished is None:
        return
    pause = floor_seconds if last_owner is owner else max(delay_seconds, last_delay, floor_seconds)
    remaining = last_finished + pause - clock()
    if remaining > 0:
        if handoff is not None and remaining > handoff.remaining(max(last_delay, floor_seconds)):
            raise handoff.refused()
        wait(remaining)


@contextmanager
def _held(
    key: str,
    delay_seconds: float,
    owner: object,
    wait: Callable[[float], None],
    handoff: _Handoff | None = None,
    floor_seconds: float = 0.0,
    exclusive: bool = False,
) -> Iterator[_HostState]:
    state = _state(key)
    _claim(state, owner, delay_seconds, wait, handoff, exclusive)
    try:
        _pause_after_another_run(state, delay_seconds, owner, wait, handoff, floor_seconds)
        yield state
    finally:
        _release(state, exclusive)


@contextmanager
def host_lease(
    url: str,
    delay_seconds: float,
    *,
    owner: object,
    wait: Callable[[float], None],
    request_allowance_seconds: float | None = None,
) -> Iterator[None]:
    """Hold the host of *url* for *owner* until the body ends; the body sends the run's requests.

    The lease starts once no other run holds the host and the larger declared
    delay has passed since another run's last request. Inside it, *owner*'s
    own requests (``paced_request`` with the same *owner*) wait only the
    pause the run keeps itself; every other run's request waits for the
    lease to end, then the larger delay from this run's last request. A
    lease that ends without a request leaves the host's last request as it was.
    A lease *owner* already holds is taken again at once, without a wait.

    With *request_allowance_seconds*, the handoff is bounded: the lease must
    start within that allowance plus the larger of *delay_seconds* and the
    delay the other run declared, counted from the call, or
    ``HostHandoffError`` is raised before the body runs.
    """
    with lease_key(
        host_key(url), delay_seconds, owner=owner, wait=wait, request_allowance_seconds=request_allowance_seconds
    ):
        yield


@contextmanager
def lease_key(
    key: str,
    delay_seconds: float,
    *,
    owner: object,
    wait: Callable[[float], None],
    request_allowance_seconds: float | None = None,
    floor_seconds: float = 0.0,
    host: str | None = None,
) -> Iterator[None]:
    """``host_lease`` for a pacing *key*; the lease also starts no sooner than *floor_seconds* after the last request.

    ``HostHandoffError`` names *host* (the key when none is given).
    """
    handoff = (
        None
        if request_allowance_seconds is None
        else _Handoff(host or key, clock(), float(request_allowance_seconds), float(delay_seconds))
    )
    with _held(key, delay_seconds, owner, wait, handoff, floor_seconds):
        yield


@contextmanager
def paced_request(url: str, delay_seconds: float, *, owner: object, wait: Callable[[float], None]) -> Iterator[None]:
    """Hold the request to *url* until the host's pause has passed; the body sends the one request.

    *owner* is one token per collector run. While another run holds the host
    (one request, or a ``host_lease``), the request waits for it. When the
    previous request to the host was another run's, the pause is the larger
    of *delay_seconds* and the delay that request declared, counted from the
    moment it finished; after the run's own request the run has already
    paused. *wait* is called with the seconds still to wait, and may raise
    to refuse a wait its caller cannot afford; the request is then not sent.
    A request that raises still counts as one the host received.
    """
    with paced_key(host_key(url), delay_seconds, owner=owner, wait=wait):
        yield


@contextmanager
def paced_key(
    key: str,
    delay_seconds: float,
    *,
    owner: object,
    wait: Callable[[float], None],
    floor_seconds: float = 0.0,
    exclusive: bool = False,
    before: AbstractContextManager[Any] | None = None,
) -> Iterator[Any]:
    """``paced_request`` for a pacing *key*; the request also waits *floor_seconds* since the last request.

    An *exclusive* request waits, in ``HOST_POLL_SECONDS`` slices of *wait*,
    while another exclusive request to the key is in flight, the same
    owner's included. A nested exclusive request on one thread waits forever;
    the Web Door refuses it before it gets here.

    *before* is entered once the key is claimed and its pause kept, and left
    after the body; the block yields what it gives. It is where the Web Door
    waits for other processes (#1391): a raise while entering it releases the
    key and records no request, as a raising *wait* does.
    """
    with _held(key, delay_seconds, owner, wait, floor_seconds=floor_seconds, exclusive=exclusive) as state:
        with before if before is not None else nullcontext() as given:
            try:
                yield given
            finally:
                with _LOCK:
                    state.last_finished = clock()
                    state.last_delay_seconds = delay_seconds
                    state.last_owner = owner


def reset() -> None:
    """Forget every host's last request; the suite starts each test from it."""
    with _LOCK:
        _HOSTS.clear()


__all__ = [
    "HOST_POLL_REAL_SECONDS",
    "HOST_POLL_SECONDS",
    "HostHandoffError",
    "clock",
    "host_key",
    "host_lease",
    "lease_key",
    "paced_key",
    "paced_request",
    "reset",
]

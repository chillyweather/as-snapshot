"""The Web Door's decisions not to send a request, kept on the Run Tape and given back in a Night Replay (#1422).

Some requests are not sent for a reason of the moment: the time a wait
would take, or what another sender did. The door's cap was used up, by this
process or another (``cap_used_up``); the caller's wait refused a pause it
could not afford (the enrichment transport's ceiling and time left, capture's
allowance, a page run's allowance or the stage's deadline); a page run could
not have its host within its bounded handoff (``HostHandoffError``). A
replay cannot decide these again: it waits on a virtual clock, sees no other
process and reads no file of the door.

So the night records them. Each decision point of the door asks
:func:`opened` for a :class:`Decision`, by its kind (:data:`KIND_ADMIT` for
an admission, :data:`KIND_LEASE` for a page run's lease,
:data:`KIND_CAP_ROOM` for a source's check of room in the cap,
:data:`KIND_PAUSE` for a page run's delay between two pages) and the URL.
On the night, the open web tape (:mod:`autoscout.web_tape`) counts each one
by its stage, kind and cleaned URL, and keeps, for the one the door did not
let through, which of those it was, the failure it raised (as
:mod:`autoscout.recorded_failure` records it), where (:data:`PHASE_ADMIT`,
before anything was sent; :data:`PHASE_CALL`, before transport call number
``sent``, a redirect hop when ``sent`` is above zero) and when.

In a replay of a tape that keeps them, the same count finds the night's
decision: a request the night did not send raises the night's failure at the
same point, without asking the tape for an answer and without the replay's
clock or cap deciding; any other request goes on, and no check of the moment
skips it (a wait's refusal is ignored, the cap is not checked, a lease has no
bound). A request the night never made then asks the tape and is a Tape
Miss. A tape that keeps no decisions (recorded before #1422) installs no
replayer here, and the door decides as it did before.

Only a refusal of the moment is a decision. A wait's exception is one when
its class carries :class:`RefusalOfTheMoment` or the instance was marked with
:func:`of_the_moment`; the door's own (a cap used up, its files unusable, a
handoff not kept) are named by the door. Any other exception a wait raises,
such as a programming error, is not recorded on the night and is raised in
the replay too, so a broken wait is never hidden by the tape. A refusal whose
class nobody marked fails loud instead: the replay asks the tape for the
request and ends in a Tape Miss.

The enrichment transport's wait refusing because the candidate's time is
gone (``candidate_budget_exhausted``) is a decision, marked where it is
raised. A candidate's or stage's other budget stops are not: a replay of such
a night ends in a Tape Miss, or in #1369's verdict for a stage stopped at its
budget when the stage had been given all its answers.

Outside a tape the decisions are inert: nothing is recorded and nothing
changes.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from typing import Protocol
from typing import TypeVar

E = TypeVar("E", bound=BaseException)

KIND_ADMIT = "admit"
KIND_LEASE = "lease"
KIND_CAP_ROOM = "cap_room"
KIND_PAUSE = "pause"
KINDS = frozenset({KIND_ADMIT, KIND_LEASE, KIND_CAP_ROOM, KIND_PAUSE})
# Where the night stopped: before anything was sent, or before the transport call numbered ``sent``.
PHASE_ADMIT = "admit"
PHASE_CALL = "call"
PHASES = frozenset({PHASE_ADMIT, PHASE_CALL})

_MARK = "_autoscout_refusal_of_the_moment"

Wait = Callable[[float], None]


class RefusalOfTheMoment:
    """Carried by an exception class a wait raises to refuse a pause it cannot afford now (#1422).

    A mixin with no state: the class stays the exception it was. Such a
    refusal is recorded on a taped night, and ignored in a replay that
    follows the night.
    """


def of_the_moment(exc: E) -> E:
    """Mark *exc*, of a class that is not only a refusal of the moment, as one; returns it to be raised.

    The mark is a private attribute: it is not part of the failure a tape keeps.
    """
    setattr(exc, _MARK, True)
    return exc


def is_of_the_moment(exc: BaseException) -> bool:
    """Whether *exc* is a refusal of the moment: its class carries the marker, or it was marked."""
    return isinstance(exc, RefusalOfTheMoment) or getattr(exc, _MARK, False) is True


Where = Callable[[], tuple[str, int]]


@dataclass(frozen=True)
class NightRefusal:
    """A request the night did not send: where it stopped, and the failure it raised there.

    ``raised()`` builds the failure again and moves the replay's clock to when
    the night decided.
    """

    phase: str
    sent: int
    raised: Callable[[], Exception]


class Recorder(Protocol):
    """The night's side: the open web tape."""

    def door_opened(self, kind: str, url: str) -> Any | None:
        """A note for one decision point, or ``None`` when it is not recorded (a stage not taped, say)."""

    def door_refused(self, note: Any, exc: Exception, phase: str, sent: int) -> None:
        """The request of *note* was not sent: *exc* was raised in *phase* after *sent* transport calls."""


class Replayer(Protocol):
    """A replay's side: the web tape of a night that kept its decisions."""

    def door_refusal(self, kind: str, url: str) -> NightRefusal | None:
        """What the night decided at this decision point: its refusal, or ``None`` when it went on."""


_LOCK = threading.Lock()
_RECORDERS: list[Recorder] = []
_REPLAYERS: list[Replayer] = []


@contextmanager
def recording(recorder: Recorder) -> Iterator[None]:
    """Record the door's decisions on *recorder* while the block runs."""
    with _installed(_RECORDERS, recorder):
        yield


@contextmanager
def replaying(replayer: Replayer) -> Iterator[None]:
    """Give the door the night's decisions from *replayer* while the block runs."""
    with _installed(_REPLAYERS, replayer):
        yield


@contextmanager
def _installed(slot: list[Any], value: Any) -> Iterator[None]:
    with _LOCK:
        if slot:
            raise RuntimeError("the door's decisions are already recorded or replayed in this process")
        slot.append(value)
    try:
        yield
    finally:
        with _LOCK:
            slot.clear()


def _current() -> tuple[Recorder | None, Replayer | None]:
    with _LOCK:
        return (_RECORDERS[0] if _RECORDERS else None, _REPLAYERS[0] if _REPLAYERS else None)


class Decision:
    """One decision point of the door: recorded on the night, given back in a replay, inert otherwise."""

    def __init__(
        self,
        recorder: Recorder | None = None,
        note: Any | None = None,
        *,
        follows_the_night: bool = False,
        refusal: NightRefusal | None = None,
    ) -> None:
        self._recorder = recorder
        self._note = note
        self._refusal = refusal
        self._lock = threading.Lock()
        self._refused = False
        # A replay of a tape that keeps the night's decisions: no check of the moment decides.
        self.follows_the_night = follows_the_night

    def replay(self, phase: str, sent: int) -> None:
        """In a replay, raise the night's failure when the night stopped here; otherwise do nothing."""
        refusal = self._refusal
        if refusal is not None and refusal.phase == phase and refusal.sent == sent:
            self._refusal = None
            raise refusal.raised()

    def refused(self, exc: Exception, phase: str, sent: int) -> None:
        """On the night, record that *exc* stopped the request in *phase* after *sent* calls; once."""
        if self._recorder is None or self._note is None:
            return
        with self._lock:
            if self._refused:
                return
            self._refused = True
        self._recorder.door_refused(self._note, exc, phase, sent)

    def guarded(self, wait: Wait, where: Where) -> Wait:
        """*wait* as this decision point waits with it.

        On the night a refusal of the moment it raises is recorded where
        *where* says the request is, and raised on. In a replay that follows
        the night, the night went on past every wait this one makes, so such a
        refusal is ignored: the replay's clock never decides. Any other
        exception is raised on both sides and recorded on neither.
        """
        if self.follows_the_night:

            def went_on(seconds: float) -> None:
                try:
                    wait(seconds)
                except Exception as exc:
                    if not is_of_the_moment(exc):
                        raise

            return went_on
        if self._note is None:
            return wait

        def recorded(seconds: float) -> None:
            try:
                wait(seconds)
            except Exception as exc:
                if is_of_the_moment(exc):
                    self.refused(exc, *where())
                raise

        return recorded


def opened(kind: str, url: str) -> Decision:
    """The decision point of *kind* for a request to *url*: the night's in a replay, a recorded one on a taped night."""
    recorder, replayer = _current()
    if replayer is not None:
        return Decision(follows_the_night=True, refusal=replayer.door_refusal(kind, url))
    if recorder is not None:
        note = recorder.door_opened(kind, url)
        if note is not None:
            return Decision(recorder, note)
    return Decision()


__all__ = [
    "KINDS",
    "KIND_ADMIT",
    "KIND_CAP_ROOM",
    "KIND_LEASE",
    "KIND_PAUSE",
    "PHASES",
    "PHASE_ADMIT",
    "PHASE_CALL",
    "Decision",
    "NightRefusal",
    "Recorder",
    "RefusalOfTheMoment",
    "Replayer",
    "is_of_the_moment",
    "of_the_moment",
    "opened",
    "recording",
    "replaying",
]

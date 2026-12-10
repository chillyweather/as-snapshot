"""The Web Door: the one way AutoScout sends a request to a web host (PRD #1386, #1388).

Every request to a web host goes through the door. The door reads a URL's
host as the connection will (``host_policy.read_url``), looks it up in the
Host Policy (``autoscout/host_policy.py``), and refuses before any connection
is opened: a scheme other than http or https, a host it cannot read as a
plain host name, a host or a path the table refuses, and a request past the
entry's cap. It keeps the host's pause and checks every redirect hop against
the table. Reading and decoding a response stay with the caller.

Three entries:

- ``admit(url, delay_seconds, owner=..., wait=...)``: a context manager. On
  entry it refuses or paces; it yields an :class:`Admission`, whose ``open``
  sends the one request (from any thread). The request counts as finished
  when the body ends, so a caller that reads the response on a worker thread
  under its own deadline keeps the pause measured from the end of its read.
- ``send(request, owner=..., wait=..., timeout=...)``: ``admit`` and ``open`` in
  one call, for a caller with no machinery of its own. The request counts as
  finished when the response is returned.
- ``lease(url, delay_seconds, owner=..., wait=...)``: hold a host for a page
  run, with host pacing's lease meaning and its bounded handoff.

A fetch function called inside its caller's ``admit`` finds its admission
with ``admitted(url)``: the calling thread's open admission for the URL's
pacing key (``admission_for`` gives ``None`` instead of raising). It looks it
up on the thread that entered ``admit`` and may hand it to a worker thread.

Pacing is ``autoscout/host_pacing.py``, keyed by the Host Policy entry for a
host in the table, so every Amazon site is one queue, and by host name for an
unknown host, which therefore behaves exactly as ``host_pacing`` does today.
On top of it the door waits the entry's ``min_delay_seconds`` since the
previous request to the entry finished, whoever sent it, and sends one request
to the entry at a time, whoever sends it (a lease's owner included, one after
another). So the wait before a request is the larger of what the caller's
declared delay asks and what the table asks, waited with the caller's own
*wait*. A *wait* that raises sends nothing. Loopback hosts are exempt from
policy and pacing.

A redirect hop is a request: it counts in the entry's cap, and a hop into
another Host Policy entry (or from an unknown host into one) is refused, since
that entry's pause and cap would be skipped. A hop from a host that is not
loopback to a loopback address is refused too: AutoScout's own services listen
there, and a web page must not point a request at them. A redirect rule may
carry the caller's own check of each hop (``allow``), run after the door's
checks and before the hop is sent, and the socket timeout of each hop
(``hop_timeout``) (#1392).

A hop inside an entry with a pause (``min_delay_seconds`` above zero) waits
before it is sent (#1421): the admission's own delay, the larger of the
entry's ``min_delay_seconds`` and the caller's declared delay, counted from
the end of the entry's previous transport call, the one that answered with
the redirect, and waited as one wait of the admission's *wait*. So two
requests to one entry are never closer than its pause, a hop included,
whichever of its hosts each went to. A hop to a host without an entry, or
into an entry whose ``min_delay_seconds`` is 0, is sent at once whatever the
caller declared, as before; a later hop back into the entry waits what is
left of the pause since the entry's last call. At each hop the order is: the
door's checks, then ``allow`` (so a hop either of them refuses costs no
wait), then the wait, then ``hop_timeout`` (so the socket timeout is taken
after the wait), then the cap (so a hop the cap refuses is refused after its
wait: the cap's window can free a slot during it). A *wait* that raises at a hop sends, counts and records
nothing more; the request before it was sent. The entry stays held across
processes through the hop; the record left for other processes is the end of
the last call sent (the hop's, or when the hop's wait raised, the admission's
end just after the call before it). An admission counts the transport calls
it made (``Admission.sent``), so a caller can tell a refusal or a refused
wait that sent nothing from one on a hop.

A refusal is a :class:`WebDoorRefusal`, a ``URLError``, so every handler of a
failed fetch reports it as that source's failed fetch, by name.

The door's one seam is :func:`transport`: it opens one request, one hop, and
never follows a redirect. A caller may hand it urllib handlers for its opener
(``handlers``), and only of two exact types: ``ProxyHandler`` (``ProxyHandler({})``
for no proxy) and ``HTTPCookieProcessor``. Any other handler, a subclass of
either or a handler class instead of an instance included, could follow a
redirect or rewrite the request past the door's checks, so the door refuses
it (``WebDoorUsageError``) before anything is sent. Tests replace the
transport.

Across processes (#1391, ``autoscout/cross_process_pacing.py``), for a host
with a Host Policy entry: a request starts no sooner than the pause after the
previous request to the entry finished, whichever process on the machine sent
it; one process at a time sends to the entry; a lease holds the entry against
other processes too, with its bounded handoff; and the entry's cap counts
every process's requests. The files live in ``AUTOSCOUT_WEB_DOOR_DIR``
(``~/.local/state/autoscout/web-door/`` by default). When they cannot be
written, an entry with a cap is refused (:class:`WebDoorStateUnavailable`) and
one without a cap is paced in process only. Unknown hosts and loopback stay in
process and create no file.

An entry marked ``run_server_only`` (Amazon, the PW hosts) is refused on a
machine that is not the run server (:class:`RunServerOnlyRefused`), before any
pause or connection; ``cross_process_pacing.machine_role`` says how the role
is found, and on the run server ``AUTOSCOUT_MACHINE_ROLE=run-server`` states
it for a command. :func:`entries_with_unusable_files` names the entries
whose files this process could not use. In a Night Replay
(``saved_results.replaying()``) the door skips both: no file is read or
written and no role is checked or recorded.

A decision not to send a request for a reason of the moment (a cap used up,
a wait the caller refused, a lease's handoff not kept, a page run's pause
refused through :func:`paused`) goes through ``autoscout/door_decisions.py``
(#1422): a taped night records it, and a replay of such a tape gives the
night's decision instead of deciding again.

:func:`request_counts` gives, per Host Policy entry, how many requests this
process sent and the smallest gap between two of them, with the entry's
``min_delay_seconds`` and why its files were unusable, if they were (#1391).
The weekly run writes it to its workflow log; run health names an entry whose
gap was below the table's delay. A replay counts nothing.
"""

from __future__ import annotations

import string
import threading
import urllib.error
from collections import deque
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import ExitStack
from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from http.client import HTTPMessage
from typing import Any
from typing import cast
from urllib.parse import quote
from urllib.parse import urljoin
from urllib.parse import urlparse
from urllib.parse import urlunparse
from urllib.request import BaseHandler
from urllib.request import HTTPCookieProcessor
from urllib.request import HTTPRedirectHandler
from urllib.request import ProxyHandler
from urllib.request import Request
from urllib.request import build_opener

from autoscout import cross_process_pacing
from autoscout import door_decisions
from autoscout import host_pacing
from autoscout.host_pacing import HostHandoffError
from autoscout.host_policy import HostPolicy
from autoscout.host_policy import HostPolicyEntry
from autoscout.host_policy import UnreadableUrl
from autoscout.host_policy import UnsupportedScheme
from autoscout.host_policy import committed_policy
from autoscout.host_policy import is_loopback
from autoscout.host_policy import read_url

REASON_HOST_REFUSED = "host_refused"
REASON_PATH_NOT_ALLOWED = "path_not_allowed"
REASON_CAP_USED_UP = "cap_used_up"
REASON_SCHEME_NOT_ALLOWED = "scheme_not_allowed"
REASON_URL_UNREADABLE = "url_unreadable"
REASON_REDIRECT_INTO_ANOTHER_ENTRY = "redirect_into_another_entry"
REASON_REDIRECT_TO_LOOPBACK = "redirect_to_loopback"
REASON_RUN_SERVER_ONLY = "run_server_only"
REASON_STATE_UNAVAILABLE = "web_door_state_unavailable"

# The statuses urllib's own redirect handling follows.
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


# A caller's own check of one redirect hop: called with the URL that was redirected and the next one.
HopCheck = Callable[[str, str], None]
HopTimeout = Callable[[], float]


@dataclass(frozen=True)
class RedirectRule:
    """How many redirect hops the door follows; at zero a 3xx reaches the caller as the ``HTTPError`` it is.

    Whatever the rule, a hop to a URL already reached ``HTTPRedirectHandler.max_repeats``
    times is not followed, as urllib stops a loop: the 3xx reaches the caller.

    *allow* is the caller's own check of each hop (#1392), called with the
    URL that was redirected and the next one, after the door's table checks
    and before the hop is sent. It refuses by raising its own error, which
    reaches the caller; the hop is then not sent, counted or recorded.

    *hop_timeout* gives the socket timeout of each hop (#1392): the door calls
    it after *allow* and after the hop's wait inside its entry (#1421), before
    it sends the hop. The first request keeps the
    *timeout* it was opened with; without *hop_timeout* every hop keeps it too.
    """

    max_hops: int
    allow: HopCheck | None = field(default=None, compare=False)
    hop_timeout: HopTimeout | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.max_hops < 0:
            raise ValueError("a redirect rule follows zero hops or more")


NO_REDIRECTS = RedirectRule(0)
# At most urllib's own number of hops (10), and one URL at most its repeat limit (4) times.
FOLLOW_REDIRECTS = RedirectRule(HTTPRedirectHandler.max_redirections)


def bounded_redirects(
    hops: int, *, allow: HopCheck | None = None, hop_timeout: HopTimeout | None = None
) -> RedirectRule:
    """Follow at most *hops* redirects, each checked by *allow* and timed by *hop_timeout* when given."""
    return RedirectRule(hops, allow, hop_timeout)


# ── Refusals ──────────────────────────────────────────────────────────────


def _rebuild_refusal(
    cls: type[WebDoorRefusal], message: str, entry_id: str | None, host: str, basis: str | None
) -> WebDoorRefusal:
    refusal = cls.__new__(cls)
    urllib.error.URLError.__init__(refusal, message)
    refusal.entry_id, refusal.host, refusal.basis = entry_id, host, basis
    return refusal


class WebDoorRefusal(urllib.error.URLError):
    """The door refused a request before opening any connection; nothing was sent.

    ``entry_id`` and ``basis`` are ``None`` for a refusal no Host Policy entry made
    (an unreadable URL, a scheme other than http or https).
    """

    reason_code = "web_door_refused"

    def __init__(self, host: str, problem: str, entry: HostPolicyEntry | None = None) -> None:
        self.entry_id = entry.id if entry is not None else None
        self.host = host
        self.basis = entry.basis if entry is not None else None
        named = f" (Host Policy entry {entry.id!r}: {entry.basis})" if entry is not None else ""
        super().__init__(f"Web Door refused {host or 'a URL'}: {problem}{named}")

    def __reduce__(self) -> tuple[Any, ...]:
        return (_rebuild_refusal, (type(self), self.reason, self.entry_id, self.host, self.basis))

    def describe(self) -> str:
        """The refusal for a source's failure reason: its reason code, its entry when one made it, and why."""
        entry = f", Host Policy entry {self.entry_id!r}" if self.entry_id is not None else ""
        return f"{self.reason_code}{entry}: {self.reason}"


class HostRefused(WebDoorRefusal):
    """The host, or the path asked for, is refused by its Host Policy entry."""

    reason_code = REASON_HOST_REFUSED


class PathRefused(HostRefused):
    """The host is allowed, but only on paths this request's path does not match."""

    reason_code = REASON_PATH_NOT_ALLOWED


class CapUsedUp(WebDoorRefusal):
    """The entry's cap of requests in its window is used up; the door did not wait for the window."""

    reason_code = REASON_CAP_USED_UP


class SchemeRefused(WebDoorRefusal):
    """The URL's scheme is not http or https."""

    reason_code = REASON_SCHEME_NOT_ALLOWED


class LoopbackRedirectRefused(WebDoorRefusal):
    """A redirect hop from a web host to a loopback address, where AutoScout's own services listen."""

    reason_code = REASON_REDIRECT_TO_LOOPBACK


class UrlRefused(WebDoorRefusal):
    """The door cannot read the URL's host as the plain host name or IP literal the connection would reach."""

    reason_code = REASON_URL_UNREADABLE


class RedirectRefused(WebDoorRefusal):
    """A redirect hop into another Host Policy entry than the admitted one; that entry's pause and cap would be skipped."""

    reason_code = REASON_REDIRECT_INTO_ANOTHER_ENTRY


class RunServerOnlyRefused(WebDoorRefusal):
    """The entry is read only from the run server, and this machine is not the run server (#1391)."""

    reason_code = REASON_RUN_SERVER_ONLY


class WebDoorStateUnavailable(WebDoorRefusal):
    """The entry has a cap, and the door's files that count it across processes cannot be written (#1391)."""

    reason_code = REASON_STATE_UNAVAILABLE


def _run_server_only_refusal(host: str, entry: HostPolicyEntry, why: str) -> RunServerOnlyRefused:
    override = f"{cross_process_pacing.MACHINE_ROLE_ENV}={cross_process_pacing.RUN_SERVER}"
    return RunServerOnlyRefused(
        host,
        f"only the run server reads Host Policy entry {entry.id!r}, and {why}; "
        f"if this machine is the run server, set {override} for the command",
        entry,
    )


def _replaying() -> bool:
    from autoscout.saved_results import replaying

    return replaying()


class WebDoorUsageError(RuntimeError):
    """A caller used the door against its meaning: a second ``open``, another host's URL, a nested ``admit``."""


# ── The transport: the door's one seam ───────────────────────────────────


class _OneHop(HTTPRedirectHandler):
    """Follow nothing: urllib then answers a redirect as the ``HTTPError`` it is."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


# The urllib handlers a caller adds to the transport's opener: a ``ProxyHandler`` or an ``HTTPCookieProcessor``.
Handlers = tuple[BaseHandler, ...]
# The only handler types that reach the transport, matched exactly: neither follows a redirect or rewrites a request.
ALLOWED_HANDLER_TYPES: tuple[type[BaseHandler], ...] = (ProxyHandler, HTTPCookieProcessor)


def transport(request: Request, timeout: float, handlers: Handlers = ()) -> Any:
    """Open *request*, one hop, with the caller's *handlers*, and return the response; raises what urllib raises.

    Tests replace it.
    """
    return build_opener(*handlers, _OneHop()).open(request, timeout=timeout)


def _checked_handlers(handlers: Handlers) -> Handlers:
    """*handlers* as a tuple; raises ``WebDoorUsageError`` for one whose exact type is not an allowed one.

    A handler class instead of an instance, and a subclass of an allowed
    type, are refused too: either could follow a redirect or rewrite the
    request past the door's checks.
    """
    handlers = tuple(handlers)
    for handler in handlers:
        if type(handler) not in ALLOWED_HANDLER_TYPES:
            allowed = " and ".join(f"urllib.request.{kind.__name__}" for kind in ALLOWED_HANDLER_TYPES)
            shown = handler.__name__ if isinstance(handler, type) else type(handler).__name__
            what = f"the class {shown}" if isinstance(handler, type) else f"a {shown}"
            raise WebDoorUsageError(f"{what} cannot reach the transport: only instances of exactly {allowed} can")
    return handlers


def next_hop(
    request: Request, redirect: urllib.error.HTTPError, builder: HTTPRedirectHandler | None = None
) -> Request | None:
    """The request urllib's redirect handling would send next for *redirect*, or ``None`` without a target.

    The target is resolved as ``HTTPRedirectHandler.http_error_302`` resolves
    it (a relative Location against *request*, quoted); the method and header
    rules are its ``redirect_request``: 301, 302 and 303 become a GET without
    the body, 307 and 308 keep a GET or HEAD, and any other method raises the
    ``HTTPError`` urllib raises. A Location urllib cannot build a request from
    raises ``ValueError``. The door checks the target's scheme and host
    itself; a caller that follows a chain across Host Policy entries, one
    admission per hop (#1394), uses this to build each hop, and may pass its
    own *builder* (an ``HTTPRedirectHandler`` whose ``redirect_request``
    checks the target first) in place of urllib's.
    """
    headers = redirect.headers
    target = (headers.get("location") or headers.get("uri")) if headers is not None else None
    if not target:
        return None
    parts = urlparse(target)
    if not parts.path and parts.netloc:
        parts = parts._replace(path="/")
    target = urljoin(request.full_url, quote(urlunparse(parts), encoding="iso-8859-1", safe=string.punctuation))
    # urllib's own handler passes the response's headers, which an HTTPError carries as they came.
    message = cast(HTTPMessage, headers)
    handler = builder if builder is not None else HTTPRedirectHandler()
    return handler.redirect_request(request, redirect.fp, redirect.code, redirect.msg, message, target)


# ── The door ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Target:
    """Where a URL goes: the host the connection reaches, its pacing key and entry; ``key`` is ``None`` for loopback."""

    host: str
    key: str | None
    entry: HostPolicyEntry | None

    @property
    def floor_seconds(self) -> float:
        return self.entry.min_delay_seconds if self.entry is not None else 0.0


@dataclass
class _Counts:
    """One entry's requests in this process and its smallest gaps, as :func:`request_counts` describes them."""

    requests: int = 0
    # When this process's last admitted request to the entry ended, on host pacing's clock; ``None`` while
    # one is in flight or before the first.
    last_end: float | None = None
    in_process: float | None = None
    after_another_process: float | None = None
    # The admission whose request is in flight; its end becomes ``last_end``.
    in_flight: Admission | None = field(default=None)


def _smaller(current: float | None, gap: float) -> float:
    return gap if current is None else min(current, gap)


class WebDoor:
    """The door on one Host Policy; the module's ``admit``, ``send`` and ``lease`` use the committed one."""

    def __init__(self, policy: HostPolicy) -> None:
        self._policy = policy
        # Each entry's requests and smallest gaps in this process (``request_counts``).
        self._counts_lock = threading.Lock()
        self._counts: dict[str, _Counts] = {}
        # Guards ``_entry_locks``; each entry's lock keeps its cap count and its record in one step.
        self._cap_lock = threading.Lock()
        self._entry_locks: dict[str, threading.Lock] = {}
        self._sent: dict[str, deque[float]] = {}
        # The admissions each thread is inside, by pacing key (``admitted``).
        self._admitting = threading.local()

    @property
    def policy(self) -> HostPolicy:
        return self._policy

    def _target(self, url: str) -> _Target:
        """Read and resolve *url*; raises the refusal for its scheme, an unreadable host, or its entry."""
        try:
            reading = read_url(url)
        except UnsupportedScheme as exc:
            raise SchemeRefused("", str(exc)) from None
        except UnreadableUrl as exc:
            raise UrlRefused("", str(exc)) from None
        host = reading.host
        if is_loopback(host):
            return _Target(host, None, None)
        entry = self._policy.entry_for_host(host)
        if entry is None:
            return _Target(host, host, None)
        if entry.refused:
            raise HostRefused(host, "the host refuses AutoScout", entry)
        if not entry.allows_path(reading.path):
            raise PathRefused(host, f"the path {reading.path or '/'} is not among the entry's allowed paths", entry)
        if entry.run_server_only and not _replaying():
            self._refuse_off_the_run_server(host, entry)
        return _Target(host, f"host-policy:{entry.id}", entry)

    @staticmethod
    def _refuse_off_the_run_server(host: str, entry: HostPolicyEntry) -> None:
        try:
            role = cross_process_pacing.machine_role()
        except cross_process_pacing.MachineRoleError as exc:
            raise _run_server_only_refusal(host, entry, str(exc)) from None
        if role != cross_process_pacing.RUN_SERVER:
            raise _run_server_only_refusal(host, entry, f"this machine is {role}")

    @staticmethod
    def _shared(target: _Target) -> cross_process_pacing.Entry | None:
        """The entry's files across processes, or ``None``: an unknown host, a replay, or unusable files.

        Raises ``WebDoorStateUnavailable`` for an entry with a cap whose files
        are unusable. The first use in a scheduled start records the run
        server's role (``cross_process_pacing.note_scheduled_start``).
        """
        if target.entry is None or _replaying():
            return None
        cross_process_pacing.note_scheduled_start()
        shared = cross_process_pacing.entry(target.entry.id)
        if cross_process_pacing.usable(shared):
            return shared
        if target.entry.cap is not None:
            raise WebDoorStateUnavailable(target.host, _UNCOUNTED_CAP, target.entry)
        return None

    @contextmanager
    def _across_processes(
        self,
        target: _Target,
        delay_seconds: float,
        wait: Callable[[float], None],
        handoff: cross_process_pacing.Handoff | None = None,
    ) -> Iterator[cross_process_pacing.Hold | None]:
        """Hold the entry against other processes while the body runs (``cross_process_pacing.held``).

        Yields the hold, or ``None`` where the entry is paced in process only.
        """
        shared = self._shared(target)
        with ExitStack() as stack:
            hold: cross_process_pacing.Hold | None = None
            if shared is not None:
                try:
                    hold = stack.enter_context(
                        cross_process_pacing.held(
                            shared,
                            delay_seconds,
                            target.floor_seconds,
                            wait,
                            handoff,
                            poll_seconds=host_pacing.HOST_POLL_SECONDS,
                        )
                    )
                except cross_process_pacing.StateUnavailable as exc:
                    self._unusable(target, shared, exc)
            yield hold

    @staticmethod
    def _unusable(target: _Target, shared: cross_process_pacing.Entry, exc: OSError) -> None:
        """Remember that the entry's files failed; refuse an entry with a cap, pace one without in process."""
        cross_process_pacing.mark_unusable(shared, exc)
        if target.entry is not None and target.entry.cap is not None:
            raise WebDoorStateUnavailable(target.host, _UNCOUNTED_CAP, target.entry) from None

    def _hop_target(self, admitted: _Target, previous: _Target, url: str) -> _Target:
        """Resolve a redirect hop: as any URL, never into another entry than the admitted one, never into loopback.

        A hop to loopback is refused unless *previous*, the request that was
        redirected, was itself to loopback.
        """
        target = self._target(url)
        if target.key is None and previous.key is not None:
            raise LoopbackRedirectRefused(target.host, f"a redirect from {previous.host} to this machine")
        entry, own = target.entry, admitted.entry
        if entry is not None and (own is None or own.id != entry.id):
            source = f"entry {own.id!r}" if own is not None else f"the unknown host {admitted.host}"
            raise RedirectRefused(target.host, f"a redirect from {source} into entry {entry.id!r}", entry)
        return target

    def _cap_at_admit(self, target: _Target) -> None:
        """Refuse when the entry's cap is used up, counting this process's requests and other processes'."""
        entry = target.entry
        if entry is None or entry.cap is None:
            return
        shared = self._shared(target)
        with self._entry_lock(entry):
            own = self._own_in_window(entry)
            if own >= entry.cap.requests:
                raise _used_up(target, entry)
            if shared is None:
                return
            try:
                others = cross_process_pacing.others_in_window(shared, entry.cap.window_seconds)
            except cross_process_pacing.StateUnavailable as exc:
                self._unusable(target, shared, exc)
                return
            if own + others >= entry.cap.requests:
                raise _used_up(target, entry)

    def free_cap_slots(self, url: str) -> int | None:
        """How many more requests the cap of *url*'s entry lets through now; ``None`` for an entry without a cap.

        Advisory (#1393): it spends no slot, and another process may spend one
        before the caller sends, when the refusal at admit still applies. It
        counts as :meth:`_cap_at_admit` does, this process's requests and, under
        the entry's lock, other processes'; a replay counts this process's only.
        The read may create the entry's empty state file. For a capped entry
        whose files are unusable it raises ``WebDoorStateUnavailable``, as
        :meth:`admit` does.
        """
        try:
            host = read_url(url).host
        except (UnsupportedScheme, UnreadableUrl):
            return None
        entry = None if is_loopback(host) else self._policy.entry_for_host(host)
        if entry is None or entry.cap is None:
            return None
        target = _Target(host, f"host-policy:{entry.id}", entry)
        shared = self._shared(target)
        with self._entry_lock(entry):
            used = self._own_in_window(entry)
            if shared is not None:
                try:
                    used += cross_process_pacing.others_in_window(shared, entry.cap.window_seconds)
                except cross_process_pacing.StateUnavailable as exc:
                    self._unusable(target, shared, exc)
        return max(0, entry.cap.requests - used)

    def check_cap_room(self, url: str, needed: int) -> None:
        """Raise ``CapUsedUp`` before any request when *url*'s entry's cap has room for fewer than *needed* (#1393).

        Advisory, as :meth:`free_cap_slots` is: another process may spend a
        slot in between, and the refusal at the request still applies. An
        entry without a cap always has room. In a replay of a tape that keeps
        the night's decisions (#1422) the night's answer is given instead:
        its refusal, or room.
        """
        try:
            host = read_url(url).host
        except (UnsupportedScheme, UnreadableUrl):
            return
        entry = None if is_loopback(host) else self._policy.entry_for_host(host)
        if entry is None or entry.cap is None:
            return
        decision = door_decisions.opened(door_decisions.KIND_CAP_ROOM, url)
        decision.replay(door_decisions.PHASE_ADMIT, 0)
        if decision.follows_the_night:
            return
        try:
            free = self.free_cap_slots(url)
            if free is not None and free < needed:
                raise CapUsedUp(
                    host, f"the cap has room for {free} more request(s) and the source needs {needed}", entry
                )
        except _MOMENT_REFUSALS as refusal:
            decision.refused(refusal, door_decisions.PHASE_ADMIT, 0)
            raise

    def _entry_lock(self, entry: HostPolicyEntry) -> threading.Lock:
        """The lock of *entry*'s cap count and record in this door; one per entry, so a slow file write of one
        entry never holds up another's requests."""
        with self._cap_lock:
            return self._entry_locks.setdefault(entry.id, threading.Lock())

    def _own_in_window(self, entry: HostPolicyEntry) -> int:
        """This process's requests to *entry* in its cap's window, on host pacing's clock; under its entry lock."""
        assert entry.cap is not None
        sent = self._sent.setdefault(entry.id, deque())
        now = host_pacing.clock()
        while sent and sent[0] <= now - entry.cap.window_seconds:
            sent.popleft()
        return len(sent)

    def _start(self, target: _Target, hold: cross_process_pacing.Hold | None) -> cross_process_pacing.Hold | None:
        """One transport call starts now: spend the cap and record the request across processes.

        Refuses, before any connection, when the cap is used up. The record
        is the hold's (``Hold.start``), in the same write as the cap's count;
        when the entry's files fail here, an entry with a cap is refused and
        one without goes on paced in process (the hold is then dropped).
        Returns the hold to keep using.
        """
        return self._spend(target, hold, checked=True)

    def _start_as_the_night(self, target: _Target) -> None:
        """One transport call starts now in a replay that follows the night (#1422): counted, never refused.

        The night sent this request, so its cap had room; a replay has no hold across processes.
        """
        self._spend(target, None, checked=False)

    def _spend(
        self, target: _Target, hold: cross_process_pacing.Hold | None, *, checked: bool
    ) -> cross_process_pacing.Hold | None:
        entry = target.entry
        assert entry is not None
        cap = entry.cap
        with self._entry_lock(entry):
            own = self._own_in_window(entry) if cap is not None else 0
            if checked and cap is not None and own >= cap.requests:
                raise _used_up(target, entry)
            if hold is not None:
                try:
                    free = hold.start(None if cap is None else (cap.window_seconds, cap.requests, own))
                except cross_process_pacing.HoldEnded:
                    raise _ended_admission() from None
                except cross_process_pacing.StateUnavailable as exc:
                    self._unusable(target, hold.target, exc)
                    hold, free = None, True
                if not free:
                    raise _used_up(target, entry)
            if cap is not None:
                self._sent[entry.id].append(host_pacing.clock())
        return hold

    def _count_start(
        self,
        admission: Admission,
        entry: HostPolicyEntry,
        after_another_process: float | None,
        hop_after: float | None = None,
    ) -> None:
        """Count one transport call of *admission* to *entry*, which starts now, and the gap before it.

        The gap is measured from the end of the previous request: another
        process's, on the wall clock, when the entry's state file named it as
        the last one (*after_another_process*, from ``Hold.start``); otherwise
        this process's own, on host pacing's clock. A replay counts nothing.

        For a redirect hop, *hop_after* is when the admission's previous
        transport call to the entry ended, on host pacing's clock: the gap
        before the hop is measured from it, in process (#1421). The process
        holds the entry against other processes for the whole request, so the
        hop's ``Hold.start`` finds this process's own record
        (*after_another_process* is ``None``). A hop after the ``admit`` block
        ended is never sent (``check_open``).

        Whether the admission's block ended is kept under the counts lock, so
        its end is counted whichever thread gets there first: a worker's first
        call counted after its block ended counts its start as its end, and
        never leaves a request in flight that nothing ends.
        """
        if _replaying():
            return
        now = host_pacing.clock()
        with self._counts_lock:
            counts = self._counts.setdefault(entry.id, _Counts())
            counts.requests += 1
            if after_another_process is not None:
                counts.after_another_process = _smaller(counts.after_another_process, after_another_process)
            elif hop_after is not None:
                counts.in_process = _smaller(counts.in_process, now - hop_after)
            elif counts.last_end is not None:
                counts.in_process = _smaller(counts.in_process, now - counts.last_end)
            if admission.count_ended:
                counts.last_end, counts.in_flight = now, None
            else:
                counts.last_end, counts.in_flight = None, admission

    def _count_end(self, admission: Admission, entry: HostPolicyEntry) -> None:
        """*admission*'s ``admit`` block ended now, on host pacing's clock: its request, if it started, ended."""
        if _replaying():
            return
        now = host_pacing.clock()
        with self._counts_lock:
            admission.count_ended = True
            counts = self._counts.get(entry.id)
            if counts is not None and counts.in_flight is admission:
                counts.last_end, counts.in_flight = now, None

    def request_counts(self) -> dict[str, dict[str, Any]]:
        """Per Host Policy entry, this process's requests to it and the smallest gap between two; read-only.

        An entry is listed when this process sent it a request, or found its
        files across processes unusable. Each value is plain data:

        - ``requests``: every transport call to the entry, redirect hops
          included (the calls the cap counts).
        - ``smallest_gap_in_process_seconds``: the smallest time from the end
          of one of this process's admitted requests to the first transport
          call of its next one, on host pacing's clock (the run's monotonic
          clock, the one the pause within a process is kept on), so it is
          compared with the pause exactly. A request ends when its ``admit``
          block ends, just before host pacing records its finish, and starts
          at its first transport call, after every wait: the gap is never
          shorter than the pause the door kept. A redirect hop's gap is
          measured from the end of the transport call that answered with the
          redirect to the hop's start (#1421).
        - ``smallest_gap_after_another_process_seconds``: the same, when the
          entry's state file named another process's request as the last one
          to the entry; measured from that request's recorded end on the wall
          clock, the only clock processes share, so a clock adjustment
          between the two can move it a little.
        - ``smallest_gap_seconds``: the smaller of the two; ``None`` (each of
          the three) when fewer than two requests are known.
        - ``min_delay_seconds``: the table's delay for the entry;
          ``has_cap``: whether the entry has a cap.
        - ``unusable_files``: ``None``, or the short code of why its files
          across processes were unusable in this process
          (``cross_process_pacing.failure_code``, never the failure's text,
          which can hold a path).

        Unknown hosts and loopback are never listed. A Night Replay counts
        nothing.
        """
        unusable = cross_process_pacing.unusable_entry_codes()
        with self._counts_lock:
            counts = {entry_id: _Counts(**vars(value)) for entry_id, value in self._counts.items()}
        result: dict[str, dict[str, Any]] = {}
        for entry in sorted(self._policy.entries, key=lambda item: item.id):
            if entry.id not in counts and entry.id not in unusable:
                continue
            value = counts.get(entry.id, _Counts())
            gaps = [gap for gap in (value.in_process, value.after_another_process) if gap is not None]
            result[entry.id] = {
                "requests": value.requests,
                "smallest_gap_seconds": min(gaps) if gaps else None,
                "smallest_gap_in_process_seconds": value.in_process,
                "smallest_gap_after_another_process_seconds": value.after_another_process,
                "min_delay_seconds": entry.min_delay_seconds,
                "has_cap": entry.cap is not None,
                "unusable_files": unusable.get(entry.id),
            }
        return result

    def _open_admissions(self) -> dict[str, list[Admission]]:
        """The admissions the calling thread is inside, by pacing key, innermost last."""
        return cast(dict[str, list["Admission"]], self._admitting.__dict__.setdefault("open", {}))

    def _refuse_nested(self, target: _Target) -> None:
        """Refuse an ``admit`` inside an ``admit`` for the same entry on one thread; it would wait for itself."""
        if target.entry is not None and _tracking_key(target) in self._open_admissions():
            raise WebDoorUsageError(f"an admit for {target.host} inside another admit for the same Host Policy entry")

    @contextmanager
    def _tracked(self, admission: Admission) -> Iterator[Admission]:
        """Hold *admission* as the calling thread's open admission for its pacing key while the body runs."""
        key = _tracking_key(admission.target)
        admissions = self._open_admissions()
        admissions.setdefault(key, []).append(admission)
        try:
            with admission.held():
                yield admission
        finally:
            stack = admissions[key]
            stack.remove(admission)
            if not stack:
                del admissions[key]

    def admission_for(self, url: str) -> Admission | None:
        """The calling thread's open admission whose pacing key is *url*'s, or ``None``; never raises a refusal."""
        try:
            target = self._target(url)
        except WebDoorRefusal:
            return None
        stack = self._open_admissions().get(_tracking_key(target))
        return stack[-1] if stack else None

    def admitted(self, url: str) -> Admission:
        """The calling thread's open admission for *url*; raises ``WebDoorUsageError`` when it holds none.

        A fetcher that runs inside its caller's ``admit`` finds its admission
        here, on the thread that entered ``admit``; it may then hand it to a
        worker thread, whose ``open`` refuses once the block has ended.
        """
        admission = self.admission_for(url)
        if admission is None:
            raise WebDoorUsageError(f"no admission for {url} on this thread; open the request inside web_door.admit")
        return admission

    @contextmanager
    def admit(
        self, url: str, delay_seconds: float = 0.0, *, owner: object, wait: Callable[[float], None]
    ) -> Iterator[Admission]:
        """Refuse or pace a request to *url*, then yield the admission that opens it; it finishes when the body ends.

        While the body runs the admission is the thread's open admission for
        *url*'s pacing key (``admitted``).
        """
        target = self._target(url)
        if target.key is None:
            with self._tracked(Admission(self, target)) as admission:
                yield admission
            return
        # A decision of the moment is the night's in a replay of a tape that keeps them (#1422).
        decision = door_decisions.opened(door_decisions.KIND_ADMIT, url)
        decision.replay(door_decisions.PHASE_ADMIT, 0)
        admitted: list[Admission] = []

        def where() -> tuple[str, int]:
            if admitted:
                return door_decisions.PHASE_CALL, admitted[0].sent
            return door_decisions.PHASE_ADMIT, 0

        wait = decision.guarded(wait, where)
        with ExitStack() as stack:
            try:
                if not decision.follows_the_night:
                    self._cap_at_admit(target)
                self._refuse_nested(target)
                # Other processes are waited for after this process's claim and pause, and before host pacing
                # records the request, so a wait that raises there records nothing (``paced_key``'s *before*).
                hold = stack.enter_context(
                    host_pacing.paced_key(
                        target.key,
                        delay_seconds,
                        owner=owner,
                        wait=wait,
                        floor_seconds=target.floor_seconds,
                        exclusive=target.entry is not None,
                        before=self._across_processes(target, delay_seconds, wait),
                    )
                )
            except _MOMENT_REFUSALS as refusal:
                decision.refused(refusal, door_decisions.PHASE_ADMIT, 0)
                raise
            admission = Admission(
                self, target, hold, wait=wait, hop_pause=_hop_pause(target, delay_seconds), decision=decision
            )
            admitted.append(admission)
            with self._tracked(admission):
                yield admission

    def send(
        self,
        request: Request,
        *,
        owner: object,
        wait: Callable[[float], None],
        timeout: float,
        delay_seconds: float = 0.0,
        redirects: RedirectRule = NO_REDIRECTS,
        handlers: Handlers = (),
    ) -> Any:
        """Admit and open *request* in one call; returns the response for the caller to read and close."""
        with self.admit(request.full_url, delay_seconds, owner=owner, wait=wait) as admission:
            return admission.open(request, timeout=timeout, redirects=redirects, handlers=handlers)

    @contextmanager
    def lease(
        self,
        url: str,
        delay_seconds: float,
        *,
        owner: object,
        wait: Callable[[float], None],
        request_allowance_seconds: float | None = None,
    ) -> Iterator[None]:
        """Hold the host of *url* for *owner*'s page run; ``host_pacing.host_lease``'s meaning, refused hosts refused.

        The lease also starts no sooner than the entry's minimum delay after
        the previous request to it. A bounded handoff that cannot be kept
        raises ``HostHandoffError``, naming the host, before the body runs.
        For an entry, the lease also holds it against other processes, with
        the same bound counted from this call.
        """
        target = self._target(url)
        if target.key is None:
            yield
            return
        # A handoff the night could not keep is the night's in a replay of a tape that keeps it (#1422).
        decision = door_decisions.opened(door_decisions.KIND_LEASE, url)
        decision.replay(door_decisions.PHASE_ADMIT, 0)
        wait = decision.guarded(wait, lambda: (door_decisions.PHASE_ADMIT, 0))
        if decision.follows_the_night:
            request_allowance_seconds = None
        handoff = (
            None
            if request_allowance_seconds is None
            else cross_process_pacing.Handoff(
                cross_process_pacing.handoff_clock(),
                float(request_allowance_seconds),
                float(delay_seconds),
                _handoff_refusal(target.host, float(request_allowance_seconds)),
            )
        )
        with ExitStack() as stack:
            try:
                stack.enter_context(
                    host_pacing.lease_key(
                        target.key,
                        delay_seconds,
                        owner=owner,
                        wait=wait,
                        request_allowance_seconds=request_allowance_seconds,
                        floor_seconds=target.floor_seconds,
                        host=target.host,
                    )
                )
                stack.enter_context(self._across_processes(target, delay_seconds, wait, handoff))
            except _MOMENT_REFUSALS as refusal:
                decision.refused(refusal, door_decisions.PHASE_ADMIT, 0)
                raise
            yield

    def _open(
        self, admission: Admission, request: Request, timeout: float, redirects: RedirectRule, handlers: Handlers
    ) -> Any:
        """Open *request* through the transport for *admission*, following hops as *redirects* allows.

        Every request the transport sends, a hop included, counts in its
        entry's cap and is recorded across processes as it starts (the
        admission's hold). A hop to the entry waits the admission's hop pause
        since the end of its previous transport call to the entry, with the
        admission's *wait*, after the hop's checks and before ``hop_timeout``
        (#1421). A hop to an unknown host is neither counted nor paced. Every
        hop is opened with the same *handlers*. Before every
        transport call, the first and each hop, the admission must still be
        inside its ``admit`` block: a call after the block ended raises
        ``WebDoorUsageError`` with nothing sent, counted or recorded.
        """
        admitted, hold, decision = admission.target, admission.hold, admission.decision
        target, hops, reached = admitted, 0, {request.full_url: 1}
        # When the admission's last transport call to the entry ended, on host pacing's clock (#1421).
        entry_end: float | None = None
        while True:
            admission.check_open()
            if not hops:
                decision.replay(door_decisions.PHASE_CALL, admission.sent)
            if target.entry is not None:
                try:
                    if decision.follows_the_night:
                        self._start_as_the_night(target)
                    else:
                        hold = self._start(target, hold)
                except _MOMENT_REFUSALS as refusal:
                    decision.refused(refusal, door_decisions.PHASE_CALL, admission.sent)
                    raise
                after_another = hold.after_another_process if hold is not None else None
                self._count_start(admission, target.entry, after_another, hop_after=entry_end if hops else None)
            admission.sent += 1
            try:
                return transport(request, timeout, handlers=handlers)
            except urllib.error.HTTPError as error:
                if target.entry is not None:
                    entry_end = host_pacing.clock()
                if error.code not in REDIRECT_STATUSES or hops >= redirects.max_hops:
                    raise
                try:
                    following = next_hop(request, error)
                except ValueError as exc:  # a Location urllib cannot build a request from
                    error.close()
                    raise UrlRefused("", f"the redirect target is not a URL: {exc}") from None
                if following is None or reached.get(following.full_url, 0) >= HTTPRedirectHandler.max_repeats:
                    raise
                error.close()
                target = self._hop_target(admitted, target, following.full_url)
                if redirects.allow is not None:
                    redirects.allow(request.full_url, following.full_url)
                # A hop the night did not send for a reason of the moment is not sent in its replay (#1422).
                decision.replay(door_decisions.PHASE_CALL, admission.sent)
                if target.entry is not None and entry_end is not None:
                    admission.pause_before_hop(entry_end)
                if redirects.hop_timeout is not None:
                    timeout = redirects.hop_timeout()
                reached[following.full_url] = reached.get(following.full_url, 0) + 1
                request, hops = following, hops + 1


def _hop_pause(target: _Target, delay_seconds: float) -> float:
    """The pause before a redirect hop inside *target*'s entry (#1421): zero for a host or an entry without a pause."""
    if target.entry is None or target.entry.min_delay_seconds <= 0:
        return 0.0
    return max(target.entry.min_delay_seconds, float(delay_seconds))


def _handoff_refusal(host: str, request_allowance_seconds: float) -> Callable[[], HostHandoffError]:
    """The ``HostHandoffError`` a lease raises when another process keeps the entry past its bounded handoff."""
    bound = f"{request_allowance_seconds:g} s request allowance and the larger declared delay"
    return lambda: HostHandoffError(f"{host} was not free within one {bound}: another process held it")


def _used_up(target: _Target, entry: HostPolicyEntry) -> CapUsedUp:
    assert entry.cap is not None
    window = f"{entry.cap.requests} requests in {entry.cap.window_seconds:g} s"
    return CapUsedUp(target.host, f"the cap of {window} is used up", entry)


def _ended_admission() -> WebDoorUsageError:
    return WebDoorUsageError("an admission's request was still sending after its admit block ended; nothing was sent")


def entries_with_unusable_files() -> dict[str, str]:
    """The Host Policy entries whose files across processes this process found unusable, with the reason.

    An entry without a cap among them is paced in process only; one with a
    cap is refused (``web_door_state_unavailable``). Decided once per process
    and entry. Read-only. The reason's text can hold a path: what the
    workflow log holds is the short code in :func:`request_counts`.
    """
    return cross_process_pacing.unusable_entries()


def request_counts() -> dict[str, dict[str, Any]]:
    """:meth:`WebDoor.request_counts` of the committed door; empty when this process has not used it.

    The suite starts each test from none (:func:`reset`).
    """
    with _DEFAULT_LOCK:
        door = _DEFAULT
    return {} if door is None else door.request_counts()


# The door's own refusals of the moment (#1422): a cap used up, the files across processes unusable,
# a lease's handoff that could not be kept. A wait's refusal is the caller's, recorded where it waits.
_MOMENT_REFUSALS = (CapUsedUp, WebDoorStateUnavailable, HostHandoffError)

_UNCOUNTED_CAP = (
    "the entry has a cap, and the Web Door's files that count it across processes cannot be written "
    f"(the directory in {cross_process_pacing.WEB_DOOR_DIR_ENV}, or ~/.local/state/autoscout/web-door/)"
)


def _tracking_key(target: _Target) -> str:
    """The key an open admission is found by: its pacing key, or the loopback host it goes to."""
    return target.key if target.key is not None else f"loopback:{target.host}"


class Admission:
    """One admitted request: the only object that reaches the transport. One admission opens one request."""

    def __init__(
        self,
        door: WebDoor,
        target: _Target,
        hold: cross_process_pacing.Hold | None = None,
        *,
        wait: Callable[[float], None] | None = None,
        hop_pause: float = 0.0,
        decision: door_decisions.Decision | None = None,
    ) -> None:
        self._door = door
        self.target = target
        # The caller's wait and the pause before a hop inside the entry (#1421); a loopback admission has neither.
        self._wait = wait
        self.hop_pause = hop_pause
        # The entry's hold across processes, where it has one; each transport call is recorded on it.
        self.hold = hold
        # The admission's decision of the moment, recorded on a taped night and the night's in its replay (#1422).
        self.decision = decision if decision is not None else door_decisions.Decision()
        # Whether the end of the admit block was counted (``WebDoor.request_counts``); read and written
        # under the door's counts lock only.
        self.count_ended = False
        # How many transport calls this admission made, the first request and each hop (#1392):
        # a refusal raised while it is 0 sent nothing.
        self.sent = 0
        self._lock = threading.Lock()
        self._opened = False
        self._ended = False

    @contextmanager
    def held(self) -> Iterator[Admission]:
        """The admission while its ``admit`` body runs; afterwards it opens nothing."""
        try:
            yield self
        finally:
            with self._lock:
                self._ended = True
            if self.target.entry is not None:
                self._door._count_end(self, self.target.entry)

    def pause_before_hop(self, previous_end: float) -> None:
        """Wait, with the caller's *wait*, until the hop pause has passed since *previous_end* (host pacing's clock).

        A *wait* that raises stops the hop before it is sent (#1421).
        """
        remaining = previous_end + self.hop_pause - host_pacing.clock()
        if remaining > 0 and self._wait is not None:
            self._wait(remaining)

    def check_open(self) -> None:
        """Raise ``WebDoorUsageError`` when the ``admit`` block has ended; checked before every transport call."""
        with self._lock:
            if self._ended:
                raise _ended_admission()

    def open(
        self, request: Request, *, timeout: float, redirects: RedirectRule = NO_REDIRECTS, handlers: Handlers = ()
    ) -> Any:
        """Open *request*, which must go where the admission was given; may run on another thread.

        *handlers* are urllib handlers the transport's opener adds, each an
        instance of exactly ``ProxyHandler`` or ``HTTPCookieProcessor``; any
        other handler, a subclass of either or a handler class included, is
        refused (``WebDoorUsageError``) before anything is sent, since it could
        follow a redirect or rewrite the request past the door's checks.
        """
        handlers = _checked_handlers(handlers)
        target = self._door._target(request.full_url)
        if target.key != self.target.key:
            raise WebDoorUsageError(
                f"an admission for {self.target.host} cannot open a request to {target.host}; admit that URL"
            )
        with self._lock:
            if self._opened:
                raise WebDoorUsageError("an admission opens one request; a retry is a new admission, with its pause")
            if self._ended:
                raise WebDoorUsageError("an admission opens its request inside its admit block, not after it")
            self._opened = True
        return self._door._open(self, request, timeout, redirects, handlers)


# ── The committed door ────────────────────────────────────────────────────

_DEFAULT_LOCK = threading.Lock()
_DEFAULT: WebDoor | None = None


def committed_door() -> WebDoor:
    """The door on the committed Host Policy, one per process; raises ``HostPolicyError`` on a broken table."""
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            _DEFAULT = WebDoor(committed_policy())
        return _DEFAULT


@contextmanager
def admit(url: str, delay_seconds: float = 0.0, *, owner: object, wait: Callable[[float], None]) -> Iterator[Admission]:
    """:meth:`WebDoor.admit` on the committed Host Policy."""
    with committed_door().admit(url, delay_seconds, owner=owner, wait=wait) as admission:
        yield admission


def admitted(url: str) -> Admission:
    """:meth:`WebDoor.admitted` on the committed Host Policy."""
    return committed_door().admitted(url)


def admission_for(url: str) -> Admission | None:
    """:meth:`WebDoor.admission_for` on the committed Host Policy."""
    return committed_door().admission_for(url)


def send(
    request: Request,
    *,
    owner: object,
    wait: Callable[[float], None],
    timeout: float,
    delay_seconds: float = 0.0,
    redirects: RedirectRule = NO_REDIRECTS,
    handlers: Handlers = (),
) -> Any:
    """:meth:`WebDoor.send` on the committed Host Policy."""
    return committed_door().send(
        request,
        owner=owner,
        wait=wait,
        timeout=timeout,
        delay_seconds=delay_seconds,
        redirects=redirects,
        handlers=handlers,
    )


@contextmanager
def lease(
    url: str,
    delay_seconds: float,
    *,
    owner: object,
    wait: Callable[[float], None],
    request_allowance_seconds: float | None = None,
) -> Iterator[None]:
    """:meth:`WebDoor.lease` on the committed Host Policy."""
    with committed_door().lease(
        url, delay_seconds, owner=owner, wait=wait, request_allowance_seconds=request_allowance_seconds
    ):
        yield


def check_cap_room(url: str, needed: int) -> None:
    """:meth:`WebDoor.check_cap_room` of the committed door."""
    committed_door().check_cap_room(url, needed)


def paused(url: str, pause: Callable[[float], None], seconds: float) -> None:
    """Pause *seconds* with *pause* before a request to *url* that is not admitted yet (#1422).

    For a delay a caller keeps itself, outside an admission, such as a page
    run's delay between two pages: a *pause* that raises (a wait the caller
    cannot afford) stops the request before it is admitted. On a taped night
    that is recorded; in a replay of a tape that keeps it, the night's
    refusal is raised, and a pause the night went on after never stops it.
    """
    decision = door_decisions.opened(door_decisions.KIND_PAUSE, url)
    decision.replay(door_decisions.PHASE_ADMIT, 0)
    decision.guarded(pause, lambda: (door_decisions.PHASE_ADMIT, 0))(seconds)


def free_cap_slots(url: str) -> int | None:
    """:meth:`WebDoor.free_cap_slots` on the committed Host Policy."""
    return committed_door().free_cap_slots(url)


def reset() -> None:
    """Forget the committed door's cap counts, its request counts and this process's cross-process decisions.

    The suite starts each test from it.
    """
    global _DEFAULT
    with _DEFAULT_LOCK:
        _DEFAULT = None
    cross_process_pacing.reset()


__all__ = [
    "ALLOWED_HANDLER_TYPES",
    "FOLLOW_REDIRECTS",
    "NO_REDIRECTS",
    "REASON_CAP_USED_UP",
    "REASON_HOST_REFUSED",
    "REASON_PATH_NOT_ALLOWED",
    "REASON_REDIRECT_INTO_ANOTHER_ENTRY",
    "REASON_REDIRECT_TO_LOOPBACK",
    "REASON_RUN_SERVER_ONLY",
    "REASON_SCHEME_NOT_ALLOWED",
    "REASON_STATE_UNAVAILABLE",
    "REASON_URL_UNREADABLE",
    "Admission",
    "CapUsedUp",
    "Handlers",
    "HopCheck",
    "HopTimeout",
    "HostHandoffError",
    "HostRefused",
    "LoopbackRedirectRefused",
    "PathRefused",
    "RedirectRefused",
    "RedirectRule",
    "RunServerOnlyRefused",
    "SchemeRefused",
    "UrlRefused",
    "WebDoor",
    "WebDoorRefusal",
    "WebDoorStateUnavailable",
    "WebDoorUsageError",
    "admission_for",
    "admit",
    "admitted",
    "bounded_redirects",
    "check_cap_room",
    "committed_door",
    "entries_with_unusable_files",
    "free_cap_slots",
    "lease",
    "next_hop",
    "paused",
    "request_counts",
    "reset",
    "send",
    "transport",
]

"""Fetch a configured source page live: bounded requests, ranking paging, identity and detail pages.

Every request goes through the Web Door (``autoscout/web_door.py``, #1393): the
door looks its host up in the Host Policy, refuses a host that refuses
AutoScout, keeps the entry's pause and checks every redirect hop. One fetch of
a source sends all its requests with one owner, the capture's run token, and
the door's waits are paid from the source's capture allowance: a wait that
does not fit fails the source by name before anything is sent. The door's
seam is ``web_door.transport``; this module opens no connection itself.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from contextlib import ExitStack
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field
from datetime import date
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request

from autoscout import door_decisions
from autoscout import list_page_run
from autoscout import web_door
from autoscout.capture_deadline import CAPTURE_DEADLINE_KEY
from autoscout.capture_deadline import CaptureDeadline
from autoscout.capture_deadline import capture_deadline_for
from autoscout.client_stack import REFUSAL_HTTP_STATUSES
from autoscout.client_stack import SOURCE_REACHED_FIELD
from autoscout.client_stack import refusal_debug
from autoscout.host_policy import capped_entry_for_url
from autoscout.http_decoding import decode_bounded_http_body
from autoscout.http_decoding import stream_http_text
from autoscout.list_page_run import FAILURE_HOST_BUSY
from autoscout.list_page_run import FAILURE_WEB_DOOR_REFUSED
from autoscout.list_page_run import FAILURE_WRONG_TARGET
from autoscout.list_page_run import ListPageRun
from autoscout.list_page_run import ListPageRunError
from autoscout.list_page_run import collect_list_page_run
from autoscout.list_page_run import page_data_with_run
from autoscout.ranking_detail_route import RankingDetailRoute
from autoscout.ranking_detail_route import ranking_detail_scope
from autoscout.ranking_identity import identity_heading_matches
from autoscout.ranking_identity import ranking_identity_declared
from autoscout.ranking_identity import ranking_identity_route
from autoscout.ranking_identity import same_origin_url
from autoscout.ranking_identity import validate_ranking_identity_declaration
from autoscout.ranking_paging import PAGING_EMPTY
from autoscout.ranking_paging import PAGING_MISSING_FINAL
from autoscout.ranking_paging import PAGING_REPEATED
from autoscout.ranking_paging import PAGING_TOO_LARGE
from autoscout.ranking_paging import RankingPagingState
from autoscout.ranking_request import DEFAULT_RANKING_REQUEST
from autoscout.ranking_request import RankingRequest
from autoscout.ranking_request import ranking_request_declared
from autoscout.ranking_request import ranking_request_from_source
from autoscout.ranking_request import validate_ranking_request_declaration
from autoscout.ranking_response import UnwrappedResponse
from autoscout.ranking_response import ranking_response_field
from autoscout.ranking_response import unwrap_ranking_response
from autoscout.ranking_response import validate_ranking_response_declaration
from autoscout.runtime_budget import AMAZON_CHARTS_REQUESTS
from autoscout.runtime_budget import CAPTURE_SOURCE_TIMEOUT_SECONDS
from autoscout.source_collectors.base import CollectorRunError
from autoscout.source_collectors.base import _collector_error
from autoscout.source_collectors.base import collector_request_headers
from autoscout.source_collectors.base import likely_blocked_response
from autoscout.source_collectors.row_families import RowCapture
from autoscout.source_collectors.row_families import row_family
from autoscout.source_page_identity import BETWEEN_EDITIONS_SAFE_STATUS
from autoscout.source_page_identity import BETWEEN_EDITIONS_SKIP_PREFIX
from autoscout.source_page_identity import RANKING_DETAIL_SKIPPED_FIELD
from autoscout.source_page_identity import amazon_charts_week_url
from autoscout.source_page_identity import attach_ranking_row_diagnostics
from autoscout.source_page_identity import between_editions_reason
from autoscout.source_page_identity import incomplete_ranking_debug_for_page
from autoscout.source_page_identity import page_shape_failure_status
from autoscout.source_page_identity import parse_visible_page_identity
from autoscout.source_page_identity import ranking_detail_fetch_plan
from autoscout.source_page_identity import ranking_detail_skipped_entry
from autoscout.source_page_identity import validate_page_shape
from autoscout.source_page_identity import validate_ranking_detail_pages

_MAX_AGENT_PAGE_BYTES = 750_000


def _capture_deadline_error(deadline: CaptureDeadline) -> CollectorRunError:
    """Return the failure of a source that ran out of its own allowance."""
    return _collector_error(
        deadline.exhausted_reason,
        debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "capture_deadline"},
    )


def _request_timeout_seconds(source: dict[str, Any], deadline: CaptureDeadline | None) -> float:
    """Return the timeout for one request, bounded by the source deadline.

    The configured socket timeout still applies to every single request, so a
    hung connection is cut at the socket level as before.  A source that
    carries a capture deadline additionally cannot spend more than the time it
    has left, and stops issuing requests once that time is gone (issue #717).
    """
    socket_timeout = float(source.get("timeout_seconds", 10))
    if deadline is None:
        return socket_timeout
    remaining = deadline.remaining_seconds()
    if remaining <= 0:
        raise _capture_deadline_error(deadline)
    return min(socket_timeout, remaining)


def _streamed_response_text(
    response: Any,
    ceiling: int,
    consume: Callable[[str], None],
    *,
    deadline: CaptureDeadline | None = None,
) -> bool:
    """Hand one response to *consume* slice by slice, keeping none of it; return whether it was compressed.

    The failures are the ones ``_bounded_response_text`` reports for a whole page.
    """
    streamed = stream_http_text(
        response, ceiling, consume, remaining_seconds=(deadline.remaining_seconds if deadline is not None else None)
    )
    if streamed.timed_out and deadline is not None:
        raise _capture_deadline_error(deadline)
    if streamed.decode_failure:
        raise _collector_error(f"Agent extraction live page has {streamed.decode_failure}")
    if streamed.truncated:
        raise _collector_error(
            "Agent extraction decompressed page exceeds the response-size limit"
            if streamed.compressed
            else "Agent extraction live page exceeds the response-size limit"
        )
    return streamed.compressed


def _bounded_response_text(
    response: Any,
    max_bytes: int = _MAX_AGENT_PAGE_BYTES,
    *,
    deadline: CaptureDeadline | None = None,
) -> tuple[str, bool]:
    """Decode one bounded response through the shared HTTP decoder.

    A source carrying a capture deadline reads its body under that deadline,
    so a body that keeps arriving cannot outlive the source's allowance and a
    body that arrives after it is refused instead of published (issue #717).
    """
    decoded = decode_bounded_http_body(
        response, max_bytes, remaining_seconds=(deadline.remaining_seconds if deadline is not None else None)
    )
    if decoded.timed_out and deadline is not None:
        raise _capture_deadline_error(deadline)
    if decoded.decode_failure:
        raise _collector_error(f"Agent extraction live page has {decoded.decode_failure}")
    if decoded.truncated:
        message = (
            "Agent extraction decompressed page exceeds the response-size limit"
            if decoded.compressed
            else "Agent extraction live page exceeds the response-size limit"
        )
        raise _collector_error(message)
    return decoded.text, decoded.compressed


def parse_retry_after(value: str | None, date_header: str | None) -> float | None:
    """Parse a server-provided retry delay without consulting the local clock."""
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(int(value))
    if not date_header:
        return None
    try:
        retry_at = parsedate_to_datetime(value)
        response_date = parsedate_to_datetime(date_header)
        if retry_at.tzinfo is None or response_date.tzinfo is None:
            return None
        delay = (retry_at - response_date).total_seconds()
        return delay if delay >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass
class _SourceRequests:
    """The requests one fetch of a source has made so far (#1247).

    *succeeded* is set when a page is accepted. A streamed page counts as
    accepted once it has been read: its consumer checks it for a block page
    afterwards, so a streamed block page still counts as a request that got
    through.
    """

    succeeded: bool = False
    # Set when the host answered a request whose redirect hop was then not sent (#1421): a request got through.
    answered: bool = False
    # The capture's run token: every request of one source's fetch is sent with it (#1393).
    owner: object = field(default_factory=object)


# Open while fetch_agent_source_page runs, so each request knows whether an
# earlier one to the same source got through. A request made outside it (the
# annual rollover check) leaves the first-request marker out.
_SOURCE_REQUESTS: ContextVar[_SourceRequests | None] = ContextVar("agent_fetch_source_requests", default=None)


@contextmanager
def _source_requests() -> Iterator[None]:
    """Track the fetch's requests; a collector error raised inside says whether any got through."""
    requests = _SourceRequests()
    token = _SOURCE_REQUESTS.set(requests)
    try:
        with admitted_responses_released():
            yield
    except CollectorRunError as exc:
        exc.debug_metadata[SOURCE_REACHED_FIELD] = requests.succeeded or requests.answered
        raise
    finally:
        _SOURCE_REQUESTS.reset(token)


class AdmittedResponse:
    """A response whose Web Door admission ends when it is closed, after its body was read (#1395).

    The door counts a request as finished when its ``admit`` block ends, and
    keeps the entry's pause from then. A capture request is read by its caller
    after the request returns, so its admission stays open until the caller
    closes the response (``with ... as response:`` does), and the pause runs
    from the end of the body. Every other attribute is the response's own.
    """

    def __init__(self, response: Any, admit_block: ExitStack) -> None:
        self._response = response
        self._admit_block = admit_block
        self._closed = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def __enter__(self) -> AdmittedResponse:
        enter = getattr(self._response, "__enter__", None)
        if callable(enter):
            self._response = enter()
        return self

    def __exit__(self, *exc: Any) -> None:
        """Leave the response as its own ``with`` would, then end the admission."""
        if self._closed:
            return
        self._closed = True
        try:
            leave = getattr(self._response, "__exit__", None)
            if callable(leave):
                leave(*exc)
        finally:
            self._admit_block.close()

    def close(self) -> None:
        """Close the response, then end its admission; a second close, or one after the ``with``, does nothing."""
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._response, "close", None)
            if callable(close):
                close()
        finally:
            self._admit_block.close()


# The responses of one source's capture attempt that are still open (#1395): the attempt's end closes them,
# so a caller that never closed one does not keep its Host Policy entry held.
_OPEN_RESPONSES: ContextVar[list[AdmittedResponse] | None] = ContextVar("agent_fetch_open_responses", default=None)


@contextmanager
def admitted_responses_released() -> Iterator[None]:
    """Close, when the block ends, every admitted response opened inside it that is still open (#1395)."""
    opened: list[AdmittedResponse] = []
    token = _OPEN_RESPONSES.set(opened)
    try:
        yield
    finally:
        _OPEN_RESPONSES.reset(token)
        for response in opened:
            response.close()


def _admitted_open(
    url: str,
    *,
    owner: object,
    wait: Callable[[float], None],
    open_admitted: Callable[[web_door.Admission], Any],
) -> AdmittedResponse:
    """Admit a request to *url*, open it with *open_admitted*, and keep the admission until the response closes.

    A request that fails to open ends its admission at once, as the ``admit``
    block it replaces did.
    """
    admit_block = ExitStack()
    try:
        admission = admit_block.enter_context(web_door.admit(url, owner=owner, wait=wait))
        response = open_admitted(admission)
    except BaseException:
        admit_block.__exit__(*sys.exc_info())
        raise
    admitted = AdmittedResponse(response, admit_block)
    opened = _OPEN_RESPONSES.get()
    if opened is not None:
        opened.append(admitted)
    return admitted


def _blocked_http_error(status: int, headers: Any, *, first_request: bool | None = None) -> CollectorRunError:
    """The skip of a source the site refused with HTTP 401, 403 or 429.

    *first_request* says whether no earlier request to the source got through
    in this fetch (#1247); ``None`` when that is not tracked.
    """
    debug: dict[str, Any] = {
        "http_status": str(status),
        "collector_kind": "agent-extraction",
        "safe_failure_status": "source_blocked",
        **refusal_debug(first_request=first_request),
    }
    reason = f"Agent extraction live collection blocked by HTTP {status}"
    if status == 429:
        reason = "Agent extraction live collection rate-limited by HTTP 429"
        debug["rate_limited"] = True
        delay = parse_retry_after(headers.get("Retry-After"), headers.get("Date")) if headers else None
        if delay is not None:
            debug["retry_after_seconds"] = delay
    return _collector_error(reason, status="skipped", debug_metadata=debug)


# Issue #1163: the failure kinds a ranking detail page may lose its row to.
# The kind is set where the error is raised, only for a detail-page fetch;
# any failure without one of these kinds fails the source as before.
DETAIL_FAILURE_KIND_FIELD = "detail_failure_kind"


SKIPPABLE_DETAIL_FAILURE_KINDS = frozenset(
    {"http_status", "timeout", "dropped_connection", "redirect", "scope", "web_door_refused"}
)


_DROPPED_CONNECTION_ERRORS = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, IncompleteRead)


# A challenge page names itself early; an error body is read only this far to look for it.
_CHALLENGE_BODY_PEEK_BYTES = 65_536


def _error_body_text(response: Any) -> str:
    """Return the start of an error response's body for challenge detection, or ""."""
    try:
        raw = response.read(_CHALLENGE_BODY_PEEK_BYTES)
    except Exception:
        return ""
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else ""


def _bot_challenge_debug(headers: Any) -> dict[str, bool]:
    """Mark a response the site's bot protection answered with a challenge (Issue #1163).

    The failure keeps its status and reason; the marker only stops a ranking
    detail route from skipping the row as if one page had failed.
    """
    try:
        value = headers.get("cf-mitigated", "") if headers is not None else ""
    except Exception:
        return {}
    return {"bot_challenge": True} if str(value or "").strip().casefold() == "challenge" else {}


# The safe failure status of a request the Web Door refused outside a page run (Issue #1389); a page
# run's lease and pages fail with ``list_page_web_door_refused``.
WEB_DOOR_REFUSED_STATUS = "web_door_refused"


# A wait for the Web Door that the source's allowance cannot pay for (#1393): nothing was sent for the wait
# before a first request; at a redirect hop (#1421) the request(s) before the hop were sent and the hop was not.
HOST_WAIT_EXCEEDS_ALLOWANCE_STATUS = "host_wait_exceeds_allowance"
# A source whose host another collector kept past its bounded handoff or the capture stage's deadline (#1393).
HOST_BUSY_STATUS = "host_busy"


def _page_opener(
    url: str, follow_redirects: bool, source: dict[str, Any], deadline: CaptureDeadline | None
) -> Callable[..., Any]:
    """The opener of one bounded page, called as ``opener(request, timeout=...)``; every one goes through the Web Door.

    Inside a paced page run the calling thread holds a Web Door admission for
    the page, and the request is opened through it. Otherwise the request is
    admitted here (``web_door.admit``) with the fetch's run token and no
    declared delay, as before #1393, and a wait the capture's allowance bounds
    (``_deadline_wait``); its socket timeout is taken once the door's wait is
    over, so the wait is never added to a request the source's allowance
    already paid for. *follow_redirects* says which redirect rule the door
    keeps: every hop it follows is checked against the Host Policy, and
    without it a redirect reaches the caller as the HTTP error it is. A hop
    inside an entry with a pause waits that pause with the same wait (#1421),
    so a hop whose wait the allowance cannot pay fails the source as
    ``host_wait_exceeds_allowance``; each hop's socket timeout is taken after
    its wait, narrowed to the time the source has left.
    """
    redirects = (
        web_door.bounded_redirects(
            web_door.FOLLOW_REDIRECTS.max_hops, hop_timeout=lambda: _request_timeout_seconds(source, deadline)
        )
        if follow_redirects
        else web_door.NO_REDIRECTS
    )
    admission = web_door.admission_for(url)
    if admission is not None:
        found = admission
        return lambda request, *, timeout: _open_admitted(found, request, timeout=timeout, redirects=redirects)
    requests = _SOURCE_REQUESTS.get()
    owner = requests.owner if requests is not None else object()
    wait = _deadline_wait(deadline, url)

    def send(request: Request, *, timeout: float) -> Any:
        def open_admitted(admission: web_door.Admission) -> Any:
            after_wait = _request_timeout_seconds(source, deadline)
            return _open_admitted(admission, request, timeout=after_wait, redirects=redirects)

        # The admission ends when the caller closes the response, after reading its body (#1395).
        return _admitted_open(request.full_url, owner=owner, wait=wait, open_admitted=open_admitted)

    return send


def _open_admitted(
    admission: web_door.Admission,
    request: Request,
    *,
    timeout: float,
    redirects: web_door.RedirectRule,
    handlers: web_door.Handlers = (),
) -> Any:
    """Open *request* with *admission*; a wait refused at a redirect hop says the request(s) before it were sent.

    A hop inside an entry with a pause waits that pause (#1421). When the
    source's allowance cannot pay it, the failure stays
    ``host_wait_exceeds_allowance``, but its reason names the requests sent
    before the hop. Inside a tracked source fetch (``fetch_agent_source_page``)
    the host then counts as reached (``source_reached``); the collectors that
    send with :func:`capture_send` run outside it and get the reason only.
    """
    try:
        return admission.open(request, timeout=timeout, redirects=redirects, handlers=handlers)
    except HostWaitRefused as refused:
        if not admission.sent:
            raise
        requests = _SOURCE_REQUESTS.get()
        if requests is not None:
            requests.answered = True
        raise refused.at_hop(admission.sent) from None


def capture_send(
    request: Request,
    source: Mapping[str, Any],
    *,
    owner: object,
    collector_kind: str,
    label: str,
    timeout: float,
    redirects: web_door.RedirectRule,
) -> Any:
    """``web_door.send`` for one capture request of *source*: its wait bounded by the source's allowance (#1393).

    A wait refused at a redirect hop names the requests sent before it (#1421).
    Returns the response for the caller to read and close; the request counts
    as finished, and the entry's pause runs, from its close (#1395).
    """
    url = request.full_url
    wait = capture_door_wait(source, url, collector_kind=collector_kind, label=label)
    return _admitted_open(
        url,
        owner=owner,
        wait=wait,
        open_admitted=lambda admission: _open_admitted(admission, request, timeout=timeout, redirects=redirects),
    )


def _deadline_wait(
    deadline: CaptureDeadline | None,
    url: str,
    *,
    collector_kind: str = "agent-extraction",
    label: str = "Agent extraction live collection",
) -> Callable[[float], None]:
    """A Web Door wait that fails the source at once when its capture allowance cannot pay for it.

    The failure is ``host_wait_exceeds_allowance``, not the capture deadline:
    the source did not run out of time on a request, it was not allowed to
    start one. It is still a source that ran out of its allowance, so since
    #1395 the capture's retry pass retries it as it retries
    ``capture_deadline`` (a source on an entry with a cap excepted, as
    always). Before a first request nothing was sent;
    at a redirect hop (#1421) the request(s) before it were sent and the hop
    was not (``_open_admitted`` names them). Without a deadline (a source check, a
    rollover check) the wait is only paused.
    """

    def wait(seconds: float) -> None:
        if deadline is not None and deadline.remaining_seconds() <= seconds:
            raise _host_wait_error(url, seconds, deadline, collector_kind=collector_kind, label=label)
        list_page_run.default_pause(seconds)

    return wait


def capture_door_wait(
    source: Mapping[str, Any], url: str, *, collector_kind: str, label: str
) -> Callable[[float], None]:
    """The Web Door wait of one request of *source* to *url*, bounded by the source's capture allowance (#1393)."""
    return _deadline_wait(capture_deadline_for(source), url, collector_kind=collector_kind, label=label)


class HostWaitRefused(CollectorRunError, door_decisions.RefusalOfTheMoment):
    """``host_wait_exceeds_allowance``: a Web Door wait the source's capture allowance cannot pay for (#1393).

    Raised by the wait; nothing more is sent. :meth:`at_hop` gives the same
    failure for a wait refused at a redirect hop, after requests were sent (#1421).
    """

    def __init__(self, label: str, wait: str, debug_metadata: dict[str, Any]) -> None:
        super().__init__(f"{label} stopped before a request: {wait}", debug_metadata=debug_metadata)
        self.label = label
        self.wait = wait

    def at_hop(self, sent: int) -> CollectorRunError:
        """The failure when the wait was refused at a redirect hop, after *sent* requests had been sent."""
        requests = "1 request was" if sent == 1 else f"{sent} requests were"
        return _collector_error(
            f"{self.label} stopped at a redirect hop after {requests} sent: {self.wait}; the hop was not sent",
            debug_metadata=dict(self.debug_metadata),
        )


def _host_wait_error(
    url: str, seconds: float, deadline: CaptureDeadline, *, collector_kind: str, label: str
) -> HostWaitRefused:
    entry = web_door.committed_door().policy.entry_for_url(url)
    named = f"Host Policy entry {entry.id!r}" if entry is not None else (urlsplit(url).hostname or url)
    return HostWaitRefused(
        label,
        f"the Web Door's wait of {seconds:.1f} s for {named} does not fit the source's "
        f"{deadline.allowance_seconds:.1f} s allowance",
        {
            "collector_kind": collector_kind,
            "safe_failure_status": HOST_WAIT_EXCEEDS_ALLOWANCE_STATUS,
            **({"host_policy_entry": entry.id} if entry is not None else {}),
        },
    )


def door_refusal_debug(refusal: web_door.WebDoorRefusal, collector_kind: str) -> dict[str, str]:
    """The debug metadata of a source failure the Web Door's refusal caused: its reason code and entry (#1393)."""
    return {
        "collector_kind": collector_kind,
        "safe_failure_status": WEB_DOOR_REFUSED_STATUS,
        "web_door_reason_code": refusal.reason_code,
        **({"host_policy_entry": refusal.entry_id} if refusal.entry_id is not None else {}),
    }


@contextmanager
def _holding_host(
    source: dict[str, Any],
    url: str,
    delay_seconds: float,
    owner: object,
    busy: Callable[[str], BaseException],
) -> Iterator[dict[str, Any]]:
    """Hold the host of *url* for one source's requests (``web_door.lease``) and yield the source to fetch with.

    Another collector's request in flight there ends and the larger delay
    passes before the body runs. That handoff may last one request allowance
    plus that delay (``HostHandoffError`` otherwise), and never past the
    capture stage's deadline (*busy*, called with the host, builds the error
    then). The source's allowance starts once the source holds the host, so
    the handoff is not taken out of the time its own requests and delays were
    given (Issue #1316): the yielded source carries the restarted deadline.
    """
    deadline = capture_deadline_for(source)
    host = urlsplit(url).hostname or url

    def handoff_wait(seconds: float) -> None:
        # The handoff is not paid from the source's allowance, but it never passes the stage's deadline.
        if deadline is not None and deadline.stage_remaining_seconds() <= seconds:
            # A handoff the stage's time cannot pay for is a refusal of the moment (#1422).
            raise door_decisions.of_the_moment(busy(host))
        list_page_run.default_pause(seconds)

    with web_door.lease(
        url,
        delay_seconds,
        owner=owner,
        wait=handoff_wait,
        request_allowance_seconds=float(source.get("timeout_seconds", CAPTURE_SOURCE_TIMEOUT_SECONDS)),
    ):
        yield source if deadline is None else {**source, CAPTURE_DEADLINE_KEY: deadline.restarted()}


def _web_door_refused_error(
    refusal: web_door.WebDoorRefusal,
    status: str = WEB_DOOR_REFUSED_STATUS,
    *,
    extra: Mapping[str, Any] | None = None,
) -> CollectorRunError:
    """The named source failure for a request the Web Door refused before sending it (Issue #1389).

    *status* is ``web_door_refused`` outside a page run and ``list_page_web_door_refused`` for a run's lease;
    *extra* adds debug fields, such as a detail page's failure kind.
    """
    return _collector_error(
        f"Agent extraction live collection refused by the Web Door: {refusal.describe()}",
        debug_metadata={
            **door_refusal_debug(refusal, "agent-extraction"),
            "safe_failure_status": status,
            **(extra or {}),
        },
    )


def _fetch_bounded_page(
    source: dict[str, Any],
    url_to_fetch: str,
    *,
    ranking_request: RankingRequest | None = None,
    unwrap_response: bool = True,
    strict_status: bool = False,
    consume: Callable[[str], None] | None = None,
    stream_ceiling: int = 0,
    classify_detail_failure: bool = False,
    follow_redirects: bool = True,
    json_body: bool = False,
) -> tuple[str, bool, str]:
    """Fetch one bounded page with an explicit request and unwrap policy.

    The configured ranking request applies only to the main ranking URL. Detail
    pages, identity pages, and Amazon auxiliary pages pass a plain GET request
    and keep their response body unchanged.

    With *consume*, the body is handed to it slice by slice under
    *stream_ceiling* instead of being returned, and the returned text is empty.

    With *classify_detail_failure* (a ranking detail page, Issue #1163), each
    failure names its kind under ``detail_failure_kind``, a bot-protection
    challenge is recognised by its header on any status and by its body on an
    error status, and a dropped connection fails as a classified error.
    Without it every outcome is unchanged.

    Without *follow_redirects* (a paced page run, Issue #1316) the request
    is the only one sent: a redirect is answered as the HTTP error it is,
    never followed by a second request with no pause before it. A page run's
    page opens through the calling thread's Web Door admission
    (``_page_opener``); a request the door refuses raises its
    ``WebDoorRefusal`` for the caller to name.

    With *json_body* (a declared JSON file, Issue #1337) a body that parses as
    JSON is never judged a block page by the HTML block-page phrases: "Access
    Denied" in a review the file holds is not a refusal. A body that does not
    parse is judged as any page.
    """

    def failure_kind(kind: str) -> dict[str, str]:
        return {DETAIL_FAILURE_KIND_FIELD: kind} if classify_detail_failure else {}

    requests = _SOURCE_REQUESTS.get()
    first_request = None if requests is None else not requests.succeeded

    def challenge_debug(headers: Any, error_response: Any = None) -> dict[str, Any]:
        marker: dict[str, Any] = dict(_bot_challenge_debug(headers))
        if not marker and classify_detail_failure and error_response is not None:
            if likely_blocked_response(_error_body_text(error_response)):
                marker = {"bot_challenge": True}
        return {**marker, **refusal_debug(first_request=first_request)} if marker else {}

    if consume is not None and (unwrap_response or stream_ceiling < 1):
        raise ValueError("a streamed page is neither unwrapped nor unbounded")
    request_spec = ranking_request if ranking_request is not None else ranking_request_from_source(source)
    headers = collector_request_headers()
    body: bytes | None = None
    method = "GET"
    if request_spec.is_post:
        headers.update(request_spec.headers)
        body = request_spec.body
        method = "POST"
    request = Request(url_to_fetch, data=body, method=method, headers=headers)
    deadline = capture_deadline_for(source)
    timeout_seconds = _request_timeout_seconds(source, deadline)
    open_request = _page_opener(url_to_fetch, follow_redirects, source, deadline)
    try:
        with open_request(request, timeout=timeout_seconds) as response:
            status = getattr(response, "status", None)
            if callable(status):
                status = status()
            if status is None:
                getcode = getattr(response, "getcode", None)
                status = getcode() if callable(getcode) else None
            rows_family = row_family(source)
            if status is None and rows_family is not None and rows_family.missing_status_error:
                raise _collector_error(rows_family.missing_status_error)
            response_headers = getattr(response, "headers", None)
            if strict_status and status is not None and int(status) != 200:
                if int(status) in REFUSAL_HTTP_STATUSES:
                    raise _blocked_http_error(int(status), response_headers, first_request=first_request)
                challenge = challenge_debug(response_headers, response)
                raise _collector_error(
                    f"Agent extraction live collection failed: HTTP {int(status)}",
                    debug_metadata={
                        "http_status": str(int(status)),
                        "collector_kind": "agent-extraction",
                        "safe_failure_status": "ranking_paging",
                        **(challenge or failure_kind("http_status")),
                    },
                )
            if classify_detail_failure and _bot_challenge_debug(response_headers):
                raise _collector_error(
                    "Agent extraction live collection blocked by a bot-protection challenge",
                    status="skipped",
                    debug_metadata={
                        "safe_debug_status": "blocked",
                        "safe_failure_status": "source_blocked",
                        "collector_kind": "agent-extraction",
                        "bot_challenge": True,
                        **refusal_debug(first_request=first_request),
                    },
                )
            resolved_url = response.geturl()
            if consume is not None:
                text = ""
                content_decoded = _streamed_response_text(response, stream_ceiling, consume, deadline=deadline)
            else:
                text, content_decoded = _bounded_response_text(
                    response, int(source.get("max_response_bytes", _MAX_AGENT_PAGE_BYTES)), deadline=deadline
                )
    except TimeoutError:
        # A request cut short because the source ran out of its allowance is a
        # deadline failure, not a hung socket, so the reason names the bound.
        if deadline is not None and deadline.exhausted():
            raise _capture_deadline_error(deadline)
        raise _collector_error(
            "Agent extraction live collection failed: request timed out",
            debug_metadata={
                "collector_kind": "agent-extraction",
                "safe_failure_status": "request_timeout",
                **failure_kind("timeout"),
            },
        )
    except HTTPError as exc:
        if exc.code in REFUSAL_HTTP_STATUSES:
            raise _blocked_http_error(exc.code, exc.headers, first_request=first_request)
        challenge = challenge_debug(exc.headers, exc)
        raise _collector_error(
            f"Agent extraction live collection failed: HTTP {exc.code}",
            debug_metadata={
                "http_status": str(exc.code),
                "collector_kind": "agent-extraction",
                **(challenge or failure_kind("http_status")),
            },
        )
    except web_door.WebDoorRefusal:
        # Nothing was sent; the caller names the refusal as its source's failure (Issue #1389).
        raise
    except URLError as exc:
        if isinstance(exc.reason, TimeoutError) and deadline is not None and deadline.exhausted():
            raise _capture_deadline_error(deadline)
        if isinstance(exc.reason, TimeoutError):
            raise _collector_error(
                "Agent extraction live collection failed: request timed out",
                debug_metadata={
                    "collector_kind": "agent-extraction",
                    "safe_failure_status": "request_timeout",
                    **failure_kind("timeout"),
                },
            )
        # Only a dropped connection is page-local; a refused connection, a
        # failed name lookup or a TLS verification failure keeps no kind.
        dropped = failure_kind("dropped_connection") if isinstance(exc.reason, _DROPPED_CONNECTION_ERRORS) else {}
        raise _collector_error(f"Agent extraction live collection failed: {exc.reason}", debug_metadata=dropped or None)
    except _DROPPED_CONNECTION_ERRORS as exc:
        # A connection the server dropped after the request was sent is
        # raised unwrapped by urllib; outside a detail fetch it propagates as before.
        if not classify_detail_failure:
            raise
        if deadline is not None and deadline.exhausted():
            raise _capture_deadline_error(deadline) from exc
        raise _collector_error(
            f"Agent extraction live collection failed: connection dropped ({type(exc).__name__})",
            debug_metadata={"collector_kind": "agent-extraction", **failure_kind("dropped_connection")},
        ) from exc
    if consume is not None:
        # The caller read the page itself; a block page fails its own check.
        if requests is not None:
            requests.succeeded = True
        return text, content_decoded, resolved_url
    if likely_blocked_response(text) and not (json_body and _parses_as_json(text)):
        raise _collector_error(
            "Agent extraction live collection blocked by CAPTCHA-like response",
            status="skipped",
            debug_metadata={
                "safe_debug_status": "blocked",
                "safe_failure_status": "source_blocked",
                "collector_kind": "agent-extraction",
                **refusal_debug(first_request=first_request),
            },
        )
    if requests is not None:
        requests.succeeded = True
    if not unwrap_response:
        return text, content_decoded, resolved_url
    unwrapped = unwrap_ranking_response(text, source)
    if not unwrapped.ok:
        raise _collector_error(
            f"Agent extraction live collection failed: {unwrapped.reason}",
            debug_metadata={
                "collector_kind": "agent-extraction",
                "safe_failure_status": unwrapped.reason_code,
            },
        )
    return unwrapped.html, content_decoded, resolved_url


def _parses_as_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _same_requested_url(requested_url: str, resolved_url: str) -> bool:
    """Return whether a response stayed on the requested URL target."""
    requested = urlsplit(requested_url)
    resolved = urlsplit(resolved_url)
    return (
        same_origin_url(requested_url, resolved_url)
        and requested.path.rstrip("/") == resolved.path.rstrip("/")
        and requested.query == resolved.query
    )


def _ranking_declaration_error(source: dict[str, Any]) -> str:
    """Return a declared ranking route error before the first network request."""
    for error in (
        validate_ranking_request_declaration(source),
        validate_ranking_response_declaration(source),
        validate_ranking_identity_declaration(source),
    ):
        if error:
            return error
    return ""


def _agent_paging_failure(state: RankingPagingState, max_pages: int, max_bytes: int) -> CollectorRunError:
    """Map shared paging state to the agent collector failure contract."""
    failure = state.failure
    assert failure is not None
    if failure.kind == PAGING_EMPTY:
        message = f"Agent extraction ranking page {failure.page_number} returned empty HTML"
    elif failure.kind == PAGING_REPEATED:
        message = f"Agent extraction ranking page {failure.page_number} repeated an earlier page"
    elif failure.kind == PAGING_MISSING_FINAL:
        message = f"Agent extraction ranking page {failure.page_number} did not provide a boolean final-page value"
    elif failure.kind == PAGING_TOO_LARGE:
        message = f"Agent extraction joined ranking HTML exceeded the {max_bytes}-byte bound"
    else:
        message = f"Agent extraction ranking paging reached max_pages={max_pages} before the final page"
    safe_status = "ranking_paging_truncated" if failure.kind == PAGING_TOO_LARGE else "ranking_paging"
    return _collector_error(
        message,
        debug_metadata={
            "collector_kind": "agent-extraction",
            "safe_failure_status": safe_status,
            **({"truncated": True} if failure.kind == PAGING_TOO_LARGE else {}),
        },
    )


def _fetch_ranking_page(
    source: dict[str, Any],
    url: str,
    ranking_request: RankingRequest,
    *,
    strict_status: bool,
    page_label: str,
) -> tuple[UnwrappedResponse, bool, str]:
    """Fetch one page of the ranking and unwrap its response envelope."""
    raw, content_decoded, resolved_url = _fetch_bounded_page(
        source, url, ranking_request=ranking_request, unwrap_response=False, strict_status=strict_status
    )
    if not _same_requested_url(url, resolved_url):
        raise _collector_error(
            f"Agent extraction {page_label} resolved to a different source target",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "wrong_target"},
        )
    response = unwrap_ranking_response(raw, source)
    if not response.ok:
        raise _collector_error(
            f"Agent extraction {page_label} response envelope failed: {response.reason}",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": response.reason_code},
        )
    return response, content_decoded, resolved_url


def _fetch_declared_ranking_rows(
    source: dict[str, Any],
    url: str,
    ranking_request: RankingRequest,
    *,
    strict_status: bool,
) -> tuple[str, bool, str, UnwrappedResponse]:
    """Fetch every declared ranking page through the shared pure paging state."""
    max_bytes = int(source.get("max_response_bytes", _MAX_AGENT_PAGE_BYTES))
    first, content_decoded, resolved_url = _fetch_ranking_page(
        source, url, ranking_request, strict_status=strict_status, page_label="ranking page"
    )
    if not ranking_request.paging_declared:
        return first.html, content_decoded, resolved_url, first
    state = RankingPagingState.start(
        max_pages=ranking_request.max_pages,
        max_bytes=max_bytes,
        html=first.html,
        final_page=first.last_page_value(source),
    )
    while True:
        if state.failure is not None:
            raise _agent_paging_failure(state, ranking_request.max_pages, max_bytes)
        if state.complete:
            return state.joined_html, content_decoded, resolved_url, first
        if not state.needs_next_page:
            break
        page_number = state.page_count + 1
        page_response, _page_decoded, _page_resolved = _fetch_ranking_page(
            source,
            url,
            ranking_request.for_page(page_number),
            strict_status=strict_status,
            page_label=f"ranking page {page_number}",
        )
        state = state.append(page_response.html, page_response.last_page_value(source))
    raise _collector_error(
        f"Agent extraction ranking paging reached max_pages={ranking_request.max_pages} before the final page",
        debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "ranking_paging"},
    )


def _fetch_declared_identity_page(
    source: dict[str, Any],
    envelope: Mapping[str, Any],
) -> str:
    """Fetch the identity route with a bounded plain GET and retain its HTML."""
    route = ranking_identity_route(source)
    if route is None:
        return ""
    identity_url, resolve_error = route.resolve(envelope, str(source.get("url", "")).strip())
    if resolve_error:
        raise _collector_error(
            f"Agent extraction ranking identity route failed: {resolve_error}",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "identity_route"},
        )
    identity_html, _decoded, resolved_url = _fetch_bounded_page(
        source,
        identity_url,
        ranking_request=DEFAULT_RANKING_REQUEST,
        unwrap_response=False,
        strict_status=True,
    )
    if not _same_requested_url(identity_url, resolved_url):
        raise _collector_error(
            "Agent extraction ranking identity page resolved to a different target",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "identity_route"},
        )
    identity = parse_visible_page_identity(identity_html, str(source.get("visible_title_selector", "")))
    marker = str(source.get("ranking_category_marker", "")).strip()
    if not identity_heading_matches(identity.identity_texts, marker, route.resolved_tokens(envelope)):
        raise _collector_error(
            "Agent extraction ranking identity page does not state the declared category and period",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "identity_route"},
        )
    return identity_html


def _fetch_ranking_detail_page(
    source: dict[str, Any], detail_url: str, detail_route: RankingDetailRoute
) -> tuple[dict[str, Any], bool]:
    """Fetch one row's detail page, refusing a redirect or a page without its declared scope.

    A detail page the Web Door refuses, such as one whose redirect leads into
    a Host Policy entry, is that page's failure, counted against the route's
    failed-page budget like any other (#1393).
    """
    try:
        detail_html, detail_decoded, detail_resolved = _fetch_bounded_page(
            source,
            detail_url,
            ranking_request=DEFAULT_RANKING_REQUEST,
            unwrap_response=False,
            strict_status=True,
            # A route that declares no failed-page budget fetches exactly as before.
            classify_detail_failure=detail_route.max_failed_pages > 0,
        )
    except web_door.WebDoorRefusal as refusal:
        raise _web_door_refused_error(
            refusal,
            extra={DETAIL_FAILURE_KIND_FIELD: "web_door_refused"} if detail_route.max_failed_pages > 0 else None,
        ) from None
    if detail_resolved != detail_url:
        raise _collector_error(
            "Ranking detail page resolved to a different linked URL",
            debug_metadata={
                "collector_kind": "agent-extraction",
                "safe_failure_status": "detail_redirect",
                "resolved_url": detail_resolved,
                **({DETAIL_FAILURE_KIND_FIELD: "redirect"} if detail_route.max_failed_pages > 0 else {}),
            },
        )
    scope = ranking_detail_scope(detail_html, detail_route.scope_selector)
    if scope.failure_reason:
        raise _collector_error(
            f"Ranking detail page scope validation failed: {scope.failure_reason}",
            debug_metadata={
                "collector_kind": "agent-extraction",
                "safe_failure_status": "detail_scope",
                **({DETAIL_FAILURE_KIND_FIELD: "scope"} if detail_route.max_failed_pages > 0 else {}),
            },
        )
    return {
        "source_page": detail_url,
        "detail_url": detail_url,
        "resolved_url": detail_resolved,
        "html": detail_html,
    }, detail_decoded


def _detail_failure_tolerated(exc: CollectorRunError, source: dict[str, Any]) -> bool:
    """Whether one detail-page failure may skip its row instead of failing the source (Issue #1163).

    Only the failure kinds the fetch classified where it raised them qualify:
    an HTTP error status that is no block or challenge, a timeout, a dropped
    connection, a redirect to another URL, or a page without its declared
    scope. Every other failure - a block, a rate limit, a bot-protection
    challenge, a TLS or name-lookup failure, an unexpected error, a source out
    of its capture allowance - stops the source as before.
    """
    deadline = capture_deadline_for(source)
    if deadline is not None and deadline.exhausted():
        return False
    return (
        exc.status == "failed"
        and exc.debug_metadata.get(DETAIL_FAILURE_KIND_FIELD) in SKIPPABLE_DETAIL_FAILURE_KINDS
        and exc.debug_metadata.get("bot_challenge") is not True
        and exc.debug_metadata.get("safe_failure_status") != "capture_deadline"
    )


def _row_capture(config_path: Path, source: dict[str, Any], reference_date: date) -> RowCapture:
    """Give a row family the bounded plain GETs its capture is allowed to make."""
    family = row_family(source)
    # A family that declares its own response bound reads its files under it (Issue #1337).
    fetch_source = (
        {**source, "max_response_bytes": family.response_bytes(source)}
        if family is not None and family.response_bytes is not None
        else source
    )

    follows_redirects = family is None or family.follows_redirects
    json_bodies = family is not None and family.json_bodies

    def fetch(target: str) -> dict[str, Any]:
        try:
            raw, _decoded, resolved = _fetch_bounded_page(
                fetch_source,
                target,
                ranking_request=DEFAULT_RANKING_REQUEST,
                unwrap_response=False,
                strict_status=True,
                follow_redirects=follows_redirects,
                json_body=json_bodies,
            )
        except CollectorRunError as exc:
            status = str(exc.debug_metadata.get("http_status", ""))
            if follows_redirects or not status.startswith("3"):
                raise
            # The redirect was not followed; the family refuses it as a wrong target (Issue #1337).
            return {"body": "", "status": int(status), "resolved_url": target}
        return {"body": raw, "status": 200, "resolved_url": resolved}

    def scan(target: str, consume: Callable[[str], None], ceiling: int) -> dict[str, Any]:
        _empty, _decoded, resolved = _fetch_bounded_page(
            source,
            target,
            ranking_request=DEFAULT_RANKING_REQUEST,
            unwrap_response=False,
            strict_status=True,
            consume=consume,
            stream_ceiling=ceiling,
        )
        return {"status": 200, "resolved_url": resolved, "truncated": False}

    return RowCapture(config_path=config_path, source=source, reference_date=reference_date, fetch=fetch, scan=scan)


def _declared_list_page_run(source: dict[str, Any]) -> ListPageRun | None:
    """Return the source's declared page run, failing the source on an invalid declaration (Issue #1306)."""
    try:
        return ListPageRun.from_source(source)
    except ListPageRunError as exc:
        raise _collector_error(
            f"Agent extraction list page run declaration is invalid: {exc}",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": exc.reason_code},
        ) from exc


def _fetch_list_page_run(
    source: dict[str, Any], run: ListPageRun, reference_date: date
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch every page of a declared exact-book-list run, the declared delay apart (Issue #1306).

    Every page is a bounded plain GET that must answer 200 on its own URL and
    show the configured page identity before its links are judged, the page
    that ends the run included. Page 1 showing the declared between-editions
    state skips the source with its named reason and requests no further
    page. Any page that cannot be kept fails the whole source with its page
    number in the reason; no page of the run is kept without the others.

    The run first takes its host (``web_door.lease``), so another collector's
    request in flight there, such as the Kirkus pass beside capture, ends and
    the larger declared delay passes before page 1. That handoff may last one
    request allowance plus that delay, and never past the capture stage's
    deadline; a run that cannot have its host fails the source with
    ``list_page_host_busy``. The source's allowance starts once the run holds
    the host, so the handoff is not taken out of the time its own requests
    and delays were given (Issue #1316). Each page is opened through its Web
    Door admission; a request the door refuses fails the source with
    ``list_page_web_door_refused`` (Issue #1389).
    """
    run_source = source
    deadline = capture_deadline_for(source)
    decoded_pages: list[bool] = []

    def fetch_page(number: int, page_url: str) -> tuple[str, str]:
        try:
            html, content_decoded, resolved = _fetch_bounded_page(
                run_source,
                page_url,
                ranking_request=DEFAULT_RANKING_REQUEST,
                unwrap_response=False,
                strict_status=True,
                # One paced request per page: a redirect is a wrong target, not a second request (Issue #1316).
                follow_redirects=False,
            )
        except CollectorRunError as exc:
            if str(exc.debug_metadata.get("http_status", "")).startswith("3"):
                raise ListPageRunError(
                    FAILURE_WRONG_TARGET,
                    f"List page {number} answered a redirect (HTTP {exc.debug_metadata['http_status']})",
                ) from exc
            raise CollectorRunError(
                f"List page {number} of the declared run failed: {exc}",
                status=exc.status,
                debug_metadata={**exc.debug_metadata, "list_page_number": number},
            ) from exc
        decoded_pages.append(content_decoded)
        return html, resolved

    def check_page(number: int, page_url: str, html: str) -> None:
        page = {"source_page": page_url, "reference_date": reference_date.isoformat(), "html": html}
        if number == 1:
            off_season = between_editions_reason(source, page)
            if off_season:
                raise _collector_error(
                    BETWEEN_EDITIONS_SKIP_PREFIX + off_season,
                    status="skipped",
                    debug_metadata={
                        "collector_kind": "agent-extraction",
                        "safe_failure_status": BETWEEN_EDITIONS_SAFE_STATUS,
                    },
                )
        shape_error = validate_page_shape(source, page, reference_date=reference_date)
        if shape_error:
            raise _collector_error(
                f"List page {number}: {shape_error}",
                debug_metadata={
                    "collector_kind": "agent-extraction",
                    "safe_failure_status": page_shape_failure_status(shape_error),
                    "list_page_number": number,
                },
            )

    def before_wait(seconds: float) -> None:
        # A wait the source's allowance cannot pay for ends the run here, not after the sleep.
        if deadline is not None and deadline.remaining_seconds() <= seconds:
            # A refusal of the moment (#1422): a taped night records it, its replay gives it back.
            raise door_decisions.of_the_moment(_capture_deadline_error(deadline))

    def busy(host: str) -> ListPageRunError:
        return ListPageRunError(FAILURE_HOST_BUSY, f"List page run could not have {host} before the capture deadline")

    owner = object()
    try:
        with _holding_host(source, run.url, run.delay_seconds, owner, busy) as held:
            run_source, deadline = held, capture_deadline_for(held)
            pages, end = collect_list_page_run(
                run, fetch_page, check_page=check_page, before_wait=before_wait, owner=owner
            )
    except web_door.HostHandoffError as exc:
        raise _collector_error(
            f"List page run could not have its host: {exc}",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": FAILURE_HOST_BUSY},
        ) from exc
    except web_door.WebDoorRefusal as refusal:
        # The lease's own refusal; a refused page of the run is already a ListPageRunError.
        raise _web_door_refused_error(refusal, FAILURE_WEB_DOOR_REFUSED) from None
    except ListPageRunError as exc:
        raise _collector_error(
            str(exc),
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": exc.reason_code},
        ) from exc
    first = pages[0]
    page_data: dict[str, Any] = {
        "source_page": first.source_page,
        "resolved_url": first.resolved_url,
        "reference_date": reference_date.isoformat(),
        "html": first.html,
    }
    return page_data_with_run(page_data, pages, end), {
        "source_url": run.url,
        "resolved_url": first.resolved_url,
        "content_decoded": any(decoded_pages),
        "list_page_count": len(pages),
    }


def _refuse_without_cap_room(url: str, needed: int) -> None:
    """Raise ``CapUsedUp`` before any request when *url*'s entry's cap has room for fewer than *needed* (#1393).

    Advisory, as the door's read is: another process may spend a slot in
    between, and then the door's refusal at that request still applies. The
    door records the answer on a taped night and gives the night's in its
    replay (#1422).
    """
    web_door.check_cap_room(url, needed)


def _amazon_charts_page(source: dict[str, Any], url: str, label: str) -> tuple[str, bool, str]:
    """One Amazon Charts request, following no redirect (#1393, review round 1).

    A followed hop would be an Amazon request the source did not plan: its
    room in the cap is checked for its two requests before it starts
    (``_refuse_without_cap_room``), and its allowance is raised by one Amazon
    delay, which the hop's own pause (#1421) would spend before the second
    request. So a redirect answer ends the source as
    ``wrong_target``, the failure a page resolved elsewhere already gets,
    with nothing more sent.
    """
    try:
        return _fetch_bounded_page(
            source,
            url,
            ranking_request=DEFAULT_RANKING_REQUEST,
            unwrap_response=False,
            strict_status=True,
            follow_redirects=False,
        )
    except CollectorRunError as exc:
        status = str((exc.debug_metadata or {}).get("http_status", ""))
        if not (status.isdigit() and 300 <= int(status) < 400):
            raise
        raise _collector_error(
            f"Amazon Charts {label} answered a redirect (HTTP {status}); it is not followed",
            debug_metadata={
                "collector_kind": "agent-extraction",
                "safe_failure_status": "wrong_target",
                "http_status": status,
            },
        ) from None


def _fetch_amazon_charts(
    source: dict[str, Any], url: str, week_reference_date: date
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch an Amazon Charts source: its landing page, then the dated chart it names (#1393).

    Both requests go to the Host Policy's ``amazon`` entry, so they wait in
    its one queue across every Amazon site, thread and process, its delay
    apart, and count against its cap. The source takes the entry first
    (``_holding_host``): the wait for another Amazon request, such as the
    other Amazon Charts source's, is a bounded handoff that is not paid from
    the source's allowance, and the allowance, scaled for the entry's delay
    (``runtime_budget.declared_host_policy_delay_allowance``), starts once
    the source holds the entry. A wait that does not fit the allowance, a
    handoff that cannot be kept, a used-up cap and a refusal on a machine
    that is not the run server each fail the source by name, with nothing
    more sent.
    """

    def busy(host: str) -> CollectorRunError:
        return _collector_error(
            f"Amazon Charts could not have {host} before the capture deadline",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": HOST_BUSY_STATUS},
        )

    requests = _SOURCE_REQUESTS.get()
    owner = requests.owner if requests is not None else object()
    # Without room for both requests the source fails now, not after paying the lease's handoff.
    _refuse_without_cap_room(url, AMAZON_CHARTS_REQUESTS)
    try:
        with _holding_host(source, url, 0.0, owner, busy) as held:
            # Live collection makes two bounded requests per run: the stable
            # landing page for week resolution, then the dated chart page.
            # Without room in the entry's cap for both, the landing page would
            # spend a request the dated chart could not follow: send neither.
            # Checked again once the entry is held: the handoff may have spent the room.
            _refuse_without_cap_room(url, AMAZON_CHARTS_REQUESTS)
            landing_html, _landing_decoded, landing_resolved = _amazon_charts_page(held, url, "landing page")
            landing = urlsplit(landing_resolved)
            configured_landing = urlsplit(url)
            if (
                not configured_landing.scheme
                or landing.scheme.casefold() != configured_landing.scheme.casefold()
                or landing.netloc.casefold() != configured_landing.netloc.casefold()
                or landing.path != configured_landing.path
                or landing.query
                or landing.fragment
            ):
                raise _collector_error(
                    "Amazon Charts landing page resolved to a different source target",
                    debug_metadata={
                        "collector_kind": "agent-extraction",
                        "safe_failure_status": "wrong_target",
                        "resolved_url": landing_resolved,
                    },
                )
            try:
                dated_url = amazon_charts_week_url(
                    landing_html,
                    url,
                    chart_path_segment=str(source.get("chart_path_segment", "")),
                    expected_page_heading=str(source.get("expected_page_heading", "")),
                    reference_date=week_reference_date,
                )
            except ValueError as exc:
                raise _collector_error(
                    f"Amazon Charts landing page could not resolve the dated nonfiction chart: {exc}",
                    debug_metadata={
                        "collector_kind": "agent-extraction",
                        "safe_failure_status": "page_shape",
                    },
                ) from exc
            dated_html, content_decoded, dated_resolved = _amazon_charts_page(held, dated_url, "dated chart")
            dated_requested = urlsplit(dated_url)
            dated_actual = urlsplit(dated_resolved)
            if (
                dated_requested.scheme.casefold() != dated_actual.scheme.casefold()
                or dated_requested.netloc.casefold() != dated_actual.netloc.casefold()
                or dated_requested.path != dated_actual.path
                or dated_requested.query != dated_actual.query
                or dated_requested.fragment != dated_actual.fragment
            ):
                raise _collector_error(
                    "Amazon Charts dated chart resolved to a different URL",
                    debug_metadata={
                        "collector_kind": "agent-extraction",
                        "safe_failure_status": "wrong_target",
                        "resolved_url": dated_resolved,
                    },
                )
            return {
                "source_page": dated_url,
                "resolved_url": dated_resolved,
                "reference_date": week_reference_date.isoformat(),
                "html": dated_html,
            }, {
                "source_url": dated_url,
                "resolved_url": dated_resolved,
                "landing_resolved_url": landing_resolved,
                "content_decoded": content_decoded,
            }
    except web_door.HostHandoffError as exc:
        raise _collector_error(
            f"Amazon Charts could not have its host: {exc}",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": HOST_BUSY_STATUS},
        ) from exc


# Issue #1393: the capped Host Policy entries a site already refused in this
# process. Amazon answers a burst with refusals; once one Amazon Charts source
# was refused, the other is not attempted in the same capture, as the Amazon
# list pass stops at its first refusal. A timeout is not a refusal.
HOST_REFUSED_EARLIER_STATUS = "host_refused_earlier"
_REFUSED_CAPPED_ENTRIES: set[str] = set()
_REFUSED_CAPPED_ENTRIES_LOCK = threading.Lock()


def forget_host_refusals() -> None:
    """Forget which capped entries refused this process; each capture starts from it, and so does each test."""
    with _REFUSED_CAPPED_ENTRIES_LOCK:
        _REFUSED_CAPPED_ENTRIES.clear()


def _answered_with_refusal(error: CollectorRunError) -> bool:
    """Whether the site refused the request: a block, a bot check, a rate limit, or HTTP 401, 403, 429 or 503."""
    debug = error.debug_metadata or {}
    return (
        debug.get("safe_failure_status") == "source_blocked"
        or debug.get("rate_limited") is True
        or debug.get("bot_challenge") is True
        or str(debug.get("http_status", "")) in {"401", "403", "429", "503"}
    )


def fetch_agent_source_page(
    config_path: Path,
    output_dir: Path,
    source: dict[str, Any],
    *,
    reference_date: date | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Fetch one configured source page live.

    A live fetch returns the page as it stands now, so week-freshness checks
    judge it against the clock date. A configured ``run_date`` is a pinned
    replay label and must not decide whether a live page is current;
    *reference_date* exists so tests can pin the clock.

    Every request of the fetch counts toward one first-request marker: a
    refusal before any request to the source got through says so, and every
    collector error the fetch raises says whether any request got through
    before it (#1247).

    Every request goes through the Web Door with the fetch's one run token;
    a request the door refuses fails the source with ``web_door_refused``,
    naming the door's reason code and Host Policy entry (#1393).
    """
    # A Night Replay keeps the same memory, in process: the first source's refusal comes from the
    # tape and the second is not asked for, as on the night (#1393).
    capped = capped_entry_for_url(str(source.get("url", "")))
    if capped is not None:
        with _REFUSED_CAPPED_ENTRIES_LOCK:
            refused_earlier = capped.id in _REFUSED_CAPPED_ENTRIES
        if refused_earlier:
            raise _collector_error(
                f"Agent extraction live collection not attempted: the site of Host Policy entry {capped.id!r} "
                "refused another source earlier in this capture",
                debug_metadata={
                    "collector_kind": "agent-extraction",
                    "safe_failure_status": HOST_REFUSED_EARLIER_STATUS,
                    "host_policy_entry": capped.id,
                },
            )
    with _source_requests():
        try:
            return _fetch_source_page(config_path, output_dir, source, reference_date=reference_date)
        except web_door.WebDoorRefusal as refusal:
            # Nothing was sent for the refused request; the source fails naming the door's reason (#1393).
            raise _web_door_refused_error(refusal) from None
        except CollectorRunError as error:
            if capped is not None and _answered_with_refusal(error):
                with _REFUSED_CAPPED_ENTRIES_LOCK:
                    _REFUSED_CAPPED_ENTRIES.add(capped.id)
            raise


def _fetch_source_page(
    config_path: Path,
    output_dir: Path,
    source: dict[str, Any],
    *,
    reference_date: date | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    week_reference_date = reference_date or date.today()
    url = str(source.get("url", "")).strip()
    if not url:
        raise _collector_error("Agent extraction live collection requires a configured source URL")
    rows_family = row_family(source)
    if rows_family is not None:
        try:
            return rows_family.capture(_row_capture(config_path, source, week_reference_date))
        except rows_family.error as exc:
            reason_code = getattr(exc, "reason_code", "")
            raise _collector_error(str(exc), debug_metadata={"safe_failure_status": reason_code}) from exc
    if source.get("amazon_charts_weekly") is True:
        return _fetch_amazon_charts(source, url, week_reference_date)
    list_run = _declared_list_page_run(source)
    if list_run is not None:
        return _fetch_list_page_run(source, list_run, week_reference_date)
    declaration_error = _ranking_declaration_error(source)
    if declaration_error:
        raise _collector_error(
            f"Agent extraction ranking declaration is invalid: {declaration_error}",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "ranking_declaration"},
        )
    ranking_request = ranking_request_from_source(source)
    strict_status = (
        ranking_request_declared(source) or bool(ranking_response_field(source)) or ranking_identity_declared(source)
    )
    text, content_decoded, resolved_url, first_response = _fetch_declared_ranking_rows(
        source, url, ranking_request, strict_status=strict_status
    )
    identity_html = _fetch_declared_identity_page(source, first_response.envelope)
    page_data: dict[str, Any] = {
        "source_page": url,
        "resolved_url": resolved_url,
        "reference_date": week_reference_date.isoformat(),
        "html": text,
    }
    if identity_html:
        page_data["identity_html"] = identity_html
    detail_debug: dict[str, Any] = {}
    detail_route = RankingDetailRoute.from_source(source)
    off_season = between_editions_reason(source, page_data)
    if off_season:
        # Not a page-shape failure: the page shows the declared state between
        # two editions, so there is nothing to extract this week.
        raise _collector_error(
            BETWEEN_EDITIONS_SKIP_PREFIX + off_season,
            status="skipped",
            debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": BETWEEN_EDITIONS_SAFE_STATUS},
        )
    shape_error = validate_page_shape(source, page_data, reference_date=week_reference_date, detail_route=detail_route)
    if shape_error:
        debug_metadata = attach_ranking_row_diagnostics(
            {
                "collector_kind": "agent-extraction",
                "safe_failure_status": page_shape_failure_status(shape_error),
            },
            text,
            source,
            shape_error,
            detail_route=detail_route,
        )
        raise _collector_error(
            shape_error,
            debug_metadata=debug_metadata,
        )
    if detail_route is not None:
        rows, plan_error = ranking_detail_fetch_plan(source, text, route=detail_route)
        if plan_error:
            raise _collector_error(
                plan_error,
                debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "detail_route"},
            )
        detail_pages: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        for row in rows:
            try:
                detail_page, detail_decoded = _fetch_ranking_detail_page(source, row.detail_url, detail_route)
            except CollectorRunError as exc:
                # Issue #1163: a declared, bounded number of rows may lose their
                # detail page; the next failure fails the source as before.
                if not _detail_failure_tolerated(exc, source) or len(skipped) >= detail_route.max_failed_pages:
                    if skipped:
                        exc.debug_metadata = {**exc.debug_metadata, "detail_pages_skipped_count": len(skipped)}
                    raise
                skipped.append(ranking_detail_skipped_entry(row, str(exc)))
                continue
            detail_pages.append(detail_page)
            detail_debug["detail_content_decoded"] = detail_decoded
        page_data["detail_pages"] = detail_pages
        if skipped:
            page_data[RANKING_DETAIL_SKIPPED_FIELD] = skipped
        detail_error = validate_ranking_detail_pages(source, page_data, route=detail_route)
        if detail_error:
            raise _collector_error(
                detail_error,
                debug_metadata={"collector_kind": "agent-extraction", "safe_failure_status": "detail_evidence"},
            )
    return page_data, {
        "source_url": url,
        "resolved_url": resolved_url,
        "content_decoded": content_decoded,
        "detail_page_count": len(page_data.get("detail_pages", [])),
        **detail_debug,
        **incomplete_ranking_debug_for_page(source, page_data, detail_route=detail_route),
    }

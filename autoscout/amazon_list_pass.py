"""The Amazon Best Sellers list pass: reads the missing lists into the Amazon list history (#1319, #1320, ADR 0026).

Each configured list is read once a week, on its weekday. A list's due date is
the newest date on or before today that falls on its weekday, and a list is
missing when the history has no snapshot dated on or after it. A manual pass
reads the missing lists, oldest due date first, at most ``lists_per_pass`` of
them. The scheduled form, started by the server's timer, reads only the
missing lists of today's weekday, and makes no pass on a weekday without
lists or on a date a pass already started (#1320).

A list is two pages (ranks 1-50 and 51-100). It is stored only when both pass
every check of :mod:`autoscout.amazon_list_page`; otherwise it fails with a
reason code, nothing of it is stored, and the other lists are unaffected. A
refusal ends the pass: no further request is made and every list not yet read
fails as ``amazon_refused``. A request given up at its deadline may still be
talking to Amazon, so it too ends the pass: it is never retried, and every
list not yet read fails as ``amazon_request_abandoned``, or as
``amazon_refused`` when the bytes it received are a refusal. A page that got a
5xx, no answer or a cut-off body is requested once more after the pause, once
a pass at most. The time allowance bounds the requests, not the storing: when
the next pause or request would pass it, the pass stops, a list whose pages
were all read is still stored, and every selected list not yet read fails as
``amazon_time_budget``. So does the request cap: a pass sends at most
``max_requests_per_pass`` requests, the retry included, and when the next
page would exceed it the pass stops the same way, every selected list not yet
read failing as ``amazon_request_cap``. A retry that no longer fits under the
cap is not sent, and its list keeps its own reason code.

One pass runs at a time: it holds the operating system's lock on
``pass.lock`` beside the history file's real location for its whole
duration, taken before the history is opened. The pass is recorded in the
history as it starts, with each list's outcome and its end, and every page
body it receives is kept seven days under ``raw/`` beside the history file's
real location.

The only way to the network is the page-fetch function: one request at a
time, a fixed pause between requests, a fixed timeout capped at the time the
pass has left, a browser User-Agent and ``Accept-Language`` (the operator's
decision, ADR 0026), no cookies, no proxy and no redirect. It never requests a
URL other than a list page. Every request goes through the Web Door
(``autoscout/web_door.py``, #1390) under the one ``amazon`` Host Policy entry,
which covers every Amazon site: the door's wait, when another Amazon request of
the process finished less than the entry's delay ago, is the pass's own pause
and its allowance pays for it. A request the door refuses ends the pass as
``amazon_web_door_refused``, never retried, and the pass's report names the
door's reason code and entry. The configuration is held to the entry: a pause
below its delay, a request cap above its cap, or a site outside it is refused.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import shutil
import string
import threading
import time
from collections import Counter
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import parse_qs
from urllib.parse import urlsplit
from urllib.request import ProxyHandler
from urllib.request import Request

from autoscout import amazon_list_page
from autoscout import web_door
from autoscout.amazon_list_history import UNUSABLE
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import HistoryError
from autoscout.amazon_list_history import Snapshot
from autoscout.amazon_list_history import StoredPosition
from autoscout.amazon_list_history import check_location
from autoscout.amazon_list_history import history_path
from autoscout.amazon_list_history import location_refused
from autoscout.host_policy import HostPolicy
from autoscout.host_policy import HostPolicyEntry
from autoscout.host_policy import HostPolicyError
from autoscout.host_policy import committed_policy
from autoscout.host_policy import url_host
from autoscout.http_decoding import decode_bounded_http_body
from autoscout.pass_lock import hold_pass_lock

PAGES_PER_LIST = 2
# A list page is about 0.7 MB decoded; the bound leaves room for a longer one.
MAX_PAGE_BYTES = 3_000_000
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

HTTP_FAILURE = "amazon_http"
TRUNCATED = amazon_list_page.TRUNCATED
LIST_SHIFTED = "amazon_list_shifted"
CONFIG_INVALID = "amazon_config_invalid"
UNKNOWN_LIST = "amazon_unknown_list"
PASS_IN_PROGRESS = "amazon_pass_in_progress"
TIME_BUDGET = "amazon_time_budget"
REQUEST_CAP = "amazon_request_cap"
REQUEST_ABANDONED = "amazon_request_abandoned"
# A request the Web Door refused before sending it: never retried, and named apart from a request with no answer.
WEB_DOOR_REFUSED = "amazon_web_door_refused"
# The reason codes that end a pass: no further request is made, and every list not yet read fails with it.
_PASS_ENDING = frozenset({amazon_list_page.REFUSED, TIME_BUDGET, REQUEST_CAP, REQUEST_ABANDONED, WEB_DOOR_REFUSED})

# The stage a scheduled pass names in its journal line when it fails.
STAGE_NAME = "amazon-lists-precollection"
SCHEDULED_SKIP_NO_LISTS = "Сбор списков Amazon по расписанию пропущен: на этот день недели списков нет."
SCHEDULED_SKIP_ATTEMPTED = "Сбор списков Amazon по расписанию пропущен: сегодня сбор уже начинался."
SCHEDULED_SKIP_RUNNING = "Сбор списков Amazon по расписанию пропущен: сбор уже идёт."

PASS_LOCK_FILENAME = "pass.lock"
RAW_PAGES_DIRNAME = "raw"
# A raw date folder this many days older than the pass's date is kept; an older one is removed.
RAW_PAGES_KEPT_DAYS = 7
# The shortest request the pass sends: its timeout is the time left, but never under a second.
MIN_REQUEST_SECONDS = 1.0
# A request still running at its deadline is waited for this much longer, then given up as no answer.
ABANDON_GRACE_SECONDS = 5.0

# The page-fetch function: a list page address and the seconds the pass has left for the request.
Fetch = Callable[[str, float], Mapping[str, Any]]


class AmazonListsConfigError(ValueError):
    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True)
class Marketplace:
    name: str
    page_url_template: str
    accept_language: str


@dataclass(frozen=True)
class ListConfig:
    list_id: str
    marketplace: str
    category_number: int
    display_name: str
    heading: str
    weekday: int

    def due_date(self, today: date) -> date:
        """The newest date on or before *today* that falls on the list's weekday."""
        return today - timedelta(days=(today.weekday() - self.weekday) % 7)


@dataclass(frozen=True)
class PassSettings:
    pause_seconds: float
    request_timeout_seconds: float
    pass_allowance_seconds: float
    lists_per_pass: int
    max_requests_per_pass: int
    user_agent: str
    marketplaces: Mapping[str, Marketplace]
    lists: tuple[ListConfig, ...]

    def page_url(self, listing: ListConfig, page_number: int) -> str:
        template = self.marketplaces[listing.marketplace].page_url_template
        return template.format(category=listing.category_number, page=page_number)


_TOP_LEVEL = {
    "pause_seconds",
    "request_timeout_seconds",
    "pass_allowance_seconds",
    "lists_per_pass",
    "max_requests_per_pass",
    "user_agent",
    "marketplaces",
    "lists",
}
_MARKETPLACE_KEYS = {"page_url_template", "accept_language"}
_LIST_KEYS = {"list_id", "marketplace", "category_number", "display_name", "heading", "weekday"}


def load_settings(path: Path, *, policy: HostPolicy | None = None) -> PassSettings:
    """Read and strictly validate the configuration at *path*, against *policy* (the committed Host Policy)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AmazonListsConfigError(CONFIG_INVALID, f"cannot read {path.name}: {exc}") from exc
    return settings_from_mapping(raw, policy=policy)


def settings_from_mapping(raw: Any, *, policy: HostPolicy | None = None) -> PassSettings:
    """Strictly validate *raw*, then hold it to the Host Policy entry its sites resolve to (``_check_policy``).

    *policy* is the committed Host Policy unless the caller gives one.
    """
    settings = _settings_from_mapping(raw)
    _check_policy(settings, policy)
    return settings


def _settings_from_mapping(raw: Any) -> PassSettings:
    def fail(message: str) -> AmazonListsConfigError:
        return AmazonListsConfigError(CONFIG_INVALID, message)

    def exact_keys(value: Any, keys: set[str], where: str) -> Mapping[str, Any]:
        if not isinstance(value, dict):
            raise fail(f"{where} must be an object")
        if set(value) != keys:
            missing, unknown = sorted(keys - set(value)), sorted(set(value) - keys)
            raise fail(f"{where}: missing {missing}, unknown {unknown}")
        return value

    def text(value: Any, where: str) -> str:
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise fail(f"{where} must be a non-empty string without surrounding spaces")
        return value

    def number(value: Any, where: str, *, minimum: float, integer: bool = False) -> Any:
        allowed = (int,) if integer else (int, float)
        if isinstance(value, bool) or not isinstance(value, allowed) or not math.isfinite(value) or value < minimum:
            raise fail(f"{where} must be a finite number of at least {minimum}")
        return value

    top = exact_keys(raw, _TOP_LEVEL, "the configuration")
    if not isinstance(top["marketplaces"], dict) or not top["marketplaces"]:
        raise fail("marketplaces must name at least one marketplace")
    marketplaces = {}
    for name, value in top["marketplaces"].items():
        entry = exact_keys(value, _MARKETPLACE_KEYS, f"marketplace {name}")
        template = text(entry["page_url_template"], f"{name} page_url_template")
        if not _template_renders_list_pages(template, name):
            raise fail(
                f"{name} page_url_template must render a Best Sellers list address,"
                f" https://www.{name}/<slug>/zgbs/books/{{category}}[/ or /ref=<token>]?...pg={{page}}"
            )
        marketplaces[name] = Marketplace(name, template, text(entry["accept_language"], f"{name} accept_language"))
    if not isinstance(top["lists"], list) or not top["lists"]:
        raise fail("lists must name at least one list")
    lists: list[ListConfig] = []
    for index, value in enumerate(top["lists"]):
        entry = exact_keys(value, _LIST_KEYS, f"list {index + 1}")
        list_id = text(entry["list_id"], f"list {index + 1} list_id")
        weekday = str(entry["weekday"]).casefold()
        if weekday not in WEEKDAYS:
            raise fail(f"list {list_id}: weekday must be one of {', '.join(WEEKDAYS)}")
        marketplace = text(entry["marketplace"], f"list {list_id} marketplace")
        if marketplace not in marketplaces:
            raise fail(f"list {list_id}: marketplace {marketplace!r} is not configured")
        listing = ListConfig(
            list_id=list_id,
            marketplace=marketplace,
            category_number=number(
                entry["category_number"], f"list {list_id} category_number", minimum=1, integer=True
            ),
            display_name=text(entry["display_name"], f"list {list_id} display_name"),
            heading=text(entry["heading"], f"list {list_id} heading"),
            weekday=WEEKDAYS.index(weekday),
        )
        if any(other.list_id == list_id for other in lists):
            raise fail(f"list {list_id} is configured twice")
        if any(
            (other.marketplace, other.category_number) == (listing.marketplace, listing.category_number)
            for other in lists
        ):
            raise fail(
                f"list {list_id}: category {listing.category_number} on {listing.marketplace} is configured twice"
            )
        lists.append(listing)
    return PassSettings(
        pause_seconds=number(top["pause_seconds"], "pause_seconds", minimum=0),
        request_timeout_seconds=number(top["request_timeout_seconds"], "request_timeout_seconds", minimum=1),
        pass_allowance_seconds=number(
            top["pass_allowance_seconds"], "pass_allowance_seconds", minimum=MIN_REQUEST_SECONDS
        ),
        lists_per_pass=number(top["lists_per_pass"], "lists_per_pass", minimum=1, integer=True),
        max_requests_per_pass=number(top["max_requests_per_pass"], "max_requests_per_pass", minimum=1, integer=True),
        user_agent=text(top["user_agent"], "user_agent"),
        marketplaces=marketplaces,
        lists=tuple(lists),
    )


def _policy_entry(settings: PassSettings, policy: HostPolicy) -> HostPolicyEntry:
    """The one Host Policy entry every marketplace's host resolves to; refuses an unknown, refused or second entry."""
    entries: dict[str, HostPolicyEntry] = {}
    for name, marketplace in settings.marketplaces.items():
        host = url_host(marketplace.page_url_template.format(category=_SAMPLE_CATEGORY, page=1))
        entry = policy.entry_for_host(host)
        if entry is None:
            raise AmazonListsConfigError(
                CONFIG_INVALID, f"marketplace {name}: its host {host} has no Host Policy entry"
            )
        if entry.refused:
            raise AmazonListsConfigError(
                CONFIG_INVALID, f"marketplace {name}: Host Policy entry {entry.id!r} refuses its host {host}"
            )
        entries[name] = entry
    if len({entry.id for entry in entries.values()}) > 1:
        named = ", ".join(f"{name} in {entry.id!r}" for name, entry in entries.items())
        raise AmazonListsConfigError(
            CONFIG_INVALID, f"the marketplaces resolve to different Host Policy entries ({named}); a pass is one queue"
        )
    return next(iter(entries.values()))


def _check_policy(settings: PassSettings, policy: HostPolicy | None) -> None:
    """Refuse a pause below the sites' Host Policy entry's delay, and a request cap above its cap."""
    try:
        table = policy if policy is not None else committed_policy()
    except HostPolicyError as exc:
        raise AmazonListsConfigError(CONFIG_INVALID, f"the Host Policy cannot be read: {exc}") from exc
    entry = _policy_entry(settings, table)
    if settings.pause_seconds < entry.min_delay_seconds:
        raise AmazonListsConfigError(
            CONFIG_INVALID,
            f"pause_seconds {settings.pause_seconds:g} is below Host Policy entry {entry.id!r}'s"
            f" min_delay_seconds {entry.min_delay_seconds:g}",
        )
    if entry.cap is not None and settings.max_requests_per_pass > entry.cap.requests:
        raise AmazonListsConfigError(
            CONFIG_INVALID,
            f"max_requests_per_pass {settings.max_requests_per_pass} is above Host Policy entry {entry.id!r}'s"
            f" cap of {entry.cap.requests} requests in {entry.cap.window_seconds:g} s",
        )


# A category number no list uses, to render the template with.
_SAMPLE_CATEGORY = 4_242_424
# A Best Sellers list route: one slug segment, the category, and at most a trailing slash or a ``ref=`` token.
_LIST_ROUTE = re.compile(r"/[A-Za-z0-9_-]+/zgbs/books/([1-9][0-9]*)(?:/|/ref=[A-Za-z0-9_.-]+)?")
_PAGE_NUMBER = re.compile(r"[1-9][0-9]*")


def list_page_address(url: str) -> tuple[str, int, int] | None:
    """The marketplace, category and page a list page address names, or ``None`` for any other address.

    The address is ``https`` on ``www.<marketplace>`` with no port, user or
    fragment; its path is exactly a list route (:data:`_LIST_ROUTE`); and its
    query holds exactly one ``pg``, a page number, beside any other keys.
    """
    try:
        parts = urlsplit(url)
        pages = parse_qs(parts.query, keep_blank_values=True).get("pg", [])
    except ValueError:
        return None
    route = _LIST_ROUTE.fullmatch(parts.path)
    if (
        parts.scheme != "https"
        or not parts.netloc.startswith("www.")
        or any(character in parts.netloc for character in ":@")
        or parts.fragment
        or route is None
        or len(pages) != 1
        or not _PAGE_NUMBER.fullmatch(pages[0])
    ):
        return None
    return parts.netloc.removeprefix("www."), int(route.group(1)), int(pages[0])


def _template_renders_list_pages(template: str, marketplace: str) -> bool:
    """Whether *template* renders, for a sample category and pages 1 and 2, exactly those list page addresses.

    Each rendered URL must be the list page address
    (:func:`list_page_address`) of *marketplace*, the sample category and
    that page. A template that does not render at all (an unmatched brace,
    an unknown field, a bad format spec) does not pass either.
    """
    try:
        fields = {field for _, field, _, _ in string.Formatter().parse(template) if field is not None}
        if fields != {"category", "page"}:
            return False
        return all(
            list_page_address(template.format(category=_SAMPLE_CATEGORY, page=page))
            == (marketplace, _SAMPLE_CATEGORY, page)
            for page in range(1, PAGES_PER_LIST + 1)
        )
    except (ValueError, KeyError, IndexError, AttributeError, TypeError):
        return False


# --- The page-fetch function ---------------------------------------------------------------


def _short_of_declared_length(response: Any, received: int) -> bool:
    """Whether the response declares a ``Content-Length`` and fewer raw bytes than it arrived."""
    headers = getattr(response, "headers", None)
    declared = headers.get("Content-Length") if headers is not None else None
    try:
        return declared is not None and received < int(declared)
    except ValueError:
        return False


def page_fetcher(settings: PassSettings) -> Fetch:
    """The one way to the network: one bounded GET, no cookie jar, no proxy, no redirect, no retry of its own.

    It sends exactly a browser User-Agent, the marketplace's
    ``Accept-Language``, ``Accept`` and ``Accept-Encoding``, and no cookie: the
    identity the list pages are served to (ADR 0026). A URL that is not page 1
    or 2 of a configured list (:func:`list_page_address`) is never requested.
    The answer is ``{"status", "body", "truncated", "resolved_url",
    "recovered_text", "received_bytes", "abandoned"}``; a request that got no
    answer has status ``None``. ``received_bytes`` are the bytes as they
    arrived, at most MAX_PAGE_BYTES of them, kept only as the raw page of a
    body that decoded to no text, never parsed. A body that ends before the ``Content-Length`` the response
    declared is truncated. A compressed body that ends before its stream does
    is truncated with an empty ``body``, and what it decoded to so far is its
    ``recovered_text``, there only to be checked for a refusal. So are the
    bytes received before the body broke off (``IncompleteRead``), before
    another error ended the read, or before the deadline passed: they are
    never a ``body``.

    It runs inside the pass's ``web_door.admit`` for the URL: it finds the
    admission on the calling thread (``web_door.admitted``) and opens it on
    its worker, with no redirect and a ``ProxyHandler`` with no proxies, so
    no proxy from the environment is used. A request the worker has not
    opened when the admit block ends is never sent. A request the door
    refuses raises its ``WebDoorRefusal`` here, on the calling thread. The
    door's transport is the seam for tests.

    The whole request, from the connection to the last byte of the body, may
    take ``request_timeout_seconds``, and no longer than the *allowance_seconds*
    the pass has left, but at least a second. A socket timeout bounds one
    receive and not an answer that trickles in, so the request runs on a
    thread of its own; one still running ABANDON_GRACE_SECONDS after its
    deadline is given up with no answer and ``abandoned`` true, the bytes it
    received so far its ``recovered_text``. Its thread may still be talking
    to the site, so the pass sends no further request.
    """
    categories = {(listing.marketplace, listing.category_number) for listing in settings.lists}

    def fetch(url: str, allowance_seconds: float | None = None) -> Mapping[str, Any]:
        address = list_page_address(url)
        if address is None or address[:2] not in categories or not 1 <= address[2] <= PAGES_PER_LIST:
            return _no_answer(url)
        admission = web_door.admitted(url)
        marketplace = settings.marketplaces[address[0]]
        headers = {
            "User-Agent": settings.user_agent,
            "Accept-Language": marketplace.accept_language,
            "Accept": "text/html",
            "Accept-Encoding": "gzip",
        }
        budget = settings.request_timeout_seconds
        if allowance_seconds is not None:
            budget = max(MIN_REQUEST_SECONDS, min(budget, allowance_seconds))
        started = time.monotonic()

        def remaining() -> float:
            return budget - (time.monotonic() - started)

        # The bytes the request received, read by this thread too when the request is given up.
        kept: list[_Received] = []
        door_refusals: list[web_door.WebDoorRefusal] = []

        def get() -> Mapping[str, Any]:
            received: _Received | None = None
            try:
                opened = admission.open(
                    Request(url, headers=headers),
                    timeout=budget,
                    redirects=web_door.NO_REDIRECTS,
                    handlers=(ProxyHandler({}),),
                )
                with opened as response:
                    received = _Received(response)
                    kept.append(received)
                    return _page_answer(response, received, remaining)
            except HTTPError as exc:
                # A refused request may still carry a bot-check page; it is read, bounded, so the pass can stop on it.
                # It is closed on every path, so a retry never overlaps its connection.
                with exc:
                    received = _Received(exc)
                    kept.append(received)
                    return _error_answer(exc, url, received, remaining)
            except web_door.WebDoorRefusal as refusal:
                # Nothing was sent: the refusal reaches the pass, which ends on it and never retries it.
                door_refusals.append(refusal)
                return _no_answer(url)
            except web_door.WebDoorUsageError:
                # The admit block ended before the worker opened the request: nothing was sent, no answer came.
                return _no_answer(url)
            except (URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
                # No answer, or one the connection broke off: the bytes that did arrive are checked for a refusal only.
                if received is None:
                    return _no_answer(url)
                return {**_no_answer(url), "recovered_text": received.text(exc), "received_bytes": received.held(exc)}

        answers: list[Mapping[str, Any]] = []
        errors: list[BaseException] = []

        def work() -> None:
            try:
                answers.append(get())
            except BaseException as exc:  # handed to the caller below, as if the request ran on its thread
                errors.append(exc)

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        worker.join(max(0.0, remaining()) + ABANDON_GRACE_SECONDS)
        if errors:
            raise errors[0]
        if door_refusals:
            raise door_refusals[0]
        if answers:
            return answers[0]
        # What arrived before the request was given up is checked for a refusal and kept, never read as a page.
        if not kept:
            return {**_no_answer(url), "abandoned": True}
        return {
            **_no_answer(url),
            "abandoned": True,
            "recovered_text": kept[-1].text(),
            "received_bytes": kept[-1].held(),
        }

    return fetch


def _page_answer(response: Any, received: _Received, remaining: Callable[[], float]) -> Mapping[str, Any]:
    """The answer of a response the request got, its body read bounded by *remaining*."""
    decoded = decode_bounded_http_body(received, MAX_PAGE_BYTES, remaining_seconds=remaining)
    return {
        "status": response.status,
        "resolved_url": response.geturl(),
        "body": decoded.text,
        "truncated": decoded.truncated
        or decoded.timed_out
        or bool(decoded.decode_failure)
        or _short_of_declared_length(response, decoded.raw_byte_count),
        # A body read past the deadline is never a page, but what arrived may be a refusal.
        "recovered_text": decoded.recovered_text or (received.text() if decoded.timed_out else ""),
        "received_bytes": received.held(),
        "abandoned": False,
    }


def _error_answer(exc: HTTPError, url: str, received: _Received, remaining: Callable[[], float]) -> Mapping[str, Any]:
    """The answer of an HTTP error status, its body read bounded by *remaining* so a bot check is seen."""
    try:
        refused = decode_bounded_http_body(received, MAX_PAGE_BYTES, remaining_seconds=remaining)
    except Exception as error:
        return {
            **_no_answer(url),
            "status": exc.code,
            "recovered_text": received.text(error),
            "received_bytes": received.held(error),
        }
    return {
        "status": exc.code,
        "resolved_url": url,
        "body": refused.text,
        "truncated": False,
        "recovered_text": refused.recovered_text or (received.text() if refused.timed_out else ""),
        "received_bytes": received.held(),
        "abandoned": False,
    }


def _no_answer(url: str) -> Mapping[str, Any]:
    return {
        "status": None,
        "resolved_url": url,
        "body": "",
        "truncated": False,
        "recovered_text": "",
        "received_bytes": b"",
        "abandoned": False,
    }


class _Received:
    """A response that keeps a copy of the bytes read from it, at most MAX_PAGE_BYTES of them.

    The bounded decoder drops what it read when the read breaks off or its
    deadline passes; the copy lets the fetch still check those bytes for a
    refusal. Every other attribute is the response's own.
    """

    def __init__(self, response: Any) -> None:
        self._response = response
        self._bytes = bytearray()
        self._headers = getattr(response, "headers", None)

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._response, name)
        if name not in {"read", "read1"}:
            return attribute

        def read(*args: Any) -> Any:
            data = attribute(*args)
            self._keep(data)
            return data

        return read

    def _keep(self, data: Any) -> None:
        if isinstance(data, str):
            data = data.encode("utf-8", errors="replace")
        if isinstance(data, bytes | bytearray):
            self._bytes += data[: max(0, MAX_PAGE_BYTES - len(self._bytes))]

    def held(self, error: BaseException | None = None) -> bytes:
        """The bytes received, with those an ``IncompleteRead`` *error* holds, at most MAX_PAGE_BYTES of them."""
        held = bytes(self._bytes)
        if isinstance(error, http.client.IncompleteRead) and isinstance(error.partial, bytes):
            held += error.partial
        return held[:MAX_PAGE_BYTES]

    def text(self, error: BaseException | None = None) -> str:
        """The bytes received, with those an ``IncompleteRead`` *error* holds, decoded and bounded; never a page."""
        held = self.held(error)
        if not held:
            return ""
        decoded = decode_bounded_http_body(_HeldBody(held, self._headers), MAX_PAGE_BYTES)
        return decoded.text or decoded.recovered_text


class _HeldBody:
    """Bytes already received, with the headers they came with, read once as a response body."""

    def __init__(self, body: bytes, headers: Any) -> None:
        self._body = body
        self.headers = headers

    def read(self, size: int = -1) -> bytes:
        body, self._body = self._body, b""
        return body


def default_pause(seconds: float) -> None:
    time.sleep(seconds)


# --- The pass ------------------------------------------------------------------------------


@dataclass(frozen=True)
class PassOutcome:
    """What one pass did, with no title, author or other page text."""

    requested: tuple[str, ...]
    stored: Mapping[str, Snapshot]
    failed: Mapping[str, str]
    not_due: tuple[str, ...]
    left_for_next_pass: tuple[str, ...]
    retry_used: bool = False
    raw_pages_written: int = 0
    raw_pages_not_written: int = 0
    pass_record_complete: bool = True
    # The Web Door's reason code and Host Policy entry when the door refused a request; empty otherwise.
    web_door_refusal: Mapping[str, str] = field(default_factory=dict)

    @property
    def nothing_missing(self) -> bool:
        return not self.requested

    def counts(self) -> dict[str, Any]:
        positions = [position for snapshot in self.stored.values() for position in snapshot.positions]
        return {
            "lists_requested": len(self.requested),
            "lists_stored": len(self.stored),
            "lists_failed": dict(sorted(Counter(self.failed.values()).items())),
            "lists_not_due": len(self.not_due),
            "lists_left_for_next_pass": len(self.left_for_next_pass),
            "positions_stored": len(positions),
            "cards_stored": sum(position.has_card for position in positions),
            "print_positions": sum(position.kind == amazon_list_page.PRINT for position in positions),
            "retry_used": int(self.retry_used),
            "raw_pages_written": self.raw_pages_written,
            "raw_pages_not_written": self.raw_pages_not_written,
            "pass_record_complete": self.pass_record_complete,
        }


def select_lists(
    settings: PassSettings,
    history: AmazonListHistory,
    today: date,
    list_ids: Sequence[str] = (),
    *,
    scheduled: bool = False,
) -> tuple[list[ListConfig], list[ListConfig], list[ListConfig]]:
    """The lists this pass reads, the lists not due, and the missing lists left for a later pass.

    The missing lists are read oldest due date first, ties in configuration
    order, at most ``lists_per_pass``. *list_ids* narrows the choice to the
    named lists, and *scheduled* to the lists of today's weekday; they too are
    read only when missing.
    """
    known = {listing.list_id for listing in settings.lists}
    unknown = sorted(set(list_ids) - known)
    if unknown:
        raise AmazonListsConfigError(UNKNOWN_LIST, f"no configured list is named {', '.join(unknown)}")
    candidates = [
        listing
        for listing in settings.lists
        if (not list_ids or listing.list_id in list_ids) and (not scheduled or listing.weekday == today.weekday())
    ]
    not_due = [
        listing
        for listing in candidates
        if history.has_snapshot_since(listing.marketplace, listing.list_id, listing.due_date(today))
    ]
    missing = sorted(
        (listing for listing in candidates if listing not in not_due),
        key=lambda listing: listing.due_date(today),
    )
    return missing[: settings.lists_per_pass], not_due, missing[settings.lists_per_pass :]


class _PassLimit(Exception):
    """The next request would take the pass past a limit: its time allowance or its request cap."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class _Requests:
    """The pass's way to the page-fetch function: the pause, the time allowance, the request cap and the one retry."""

    def __init__(
        self,
        settings: PassSettings,
        fetch: Fetch,
        pause: Callable[[float], None],
        monotonic: Callable[[], float],
    ) -> None:
        self._settings = settings
        self._fetch = fetch
        self._pause = pause
        self._monotonic = monotonic
        self._started = monotonic()
        self._count = 0
        # The pass's run token for the Web Door: its own requests keep only its own pause and the table's.
        self._owner = object()
        self.retry_used = False

    def _time_left(self) -> float:
        return self._settings.pass_allowance_seconds - (self._monotonic() - self._started)

    @property
    def may_retry(self) -> bool:
        """Whether a retry may still be sent: the pass's one retry is unused and a request is left under the cap."""
        return not self.retry_used and self._count < self._settings.max_requests_per_pass

    def _door_wait(self, seconds: float) -> None:
        """The Web Door's wait: the pass's own pause, when the allowance pays for it and a request after it."""
        if self._time_left() < seconds + MIN_REQUEST_SECONDS:
            raise _PassLimit(TIME_BUDGET)
        self._pause(seconds)

    def __call__(self, url: str, *, retry: bool = False) -> Mapping[str, Any]:
        """One request, after the pause when it is not the first, made inside the Web Door's admission.

        :class:`_PassLimit` instead, with nothing sent and no pause, when the
        request would exceed the request cap (``amazon_request_cap``), and when
        there is no time for the pause and the request (``amazon_time_budget``).
        The door may wait too, when another request to the Amazon entry
        finished less than its delay ago; that wait is the pass's pause and
        the allowance must pay for it, or nothing is sent
        (``amazon_time_budget``). A request the door refuses raises its
        ``WebDoorRefusal``. A *retry* uses the pass's one retry only when it is
        sent, after the pause and the checks; a retry that is not sent, one the
        door refuses as it is opened included, is not counted.
        """
        if self._count >= self._settings.max_requests_per_pass:
            raise _PassLimit(REQUEST_CAP)
        if self._count:
            if self._time_left() < self._settings.pause_seconds + MIN_REQUEST_SECONDS:
                raise _PassLimit(TIME_BUDGET)
            self._pause(self._settings.pause_seconds)
        with web_door.admit(url, self._settings.pause_seconds, owner=self._owner, wait=self._door_wait):
            # Taken after the door's wait, so a wait is never added to the request's own time.
            left = self._time_left()
            if left < MIN_REQUEST_SECONDS:
                raise _PassLimit(TIME_BUDGET)
            count, retry_used = self._count, self.retry_used
            self._count += 1
            self.retry_used = self.retry_used or retry
            try:
                return self._fetch(url, left)
            except web_door.WebDoorRefusal:
                # Refused as it was opened: nothing was sent, so neither the request nor the retry counts.
                self._count, self.retry_used = count, retry_used
                raise


_DATE_FOLDER = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


class _RawPages:
    """The page bodies of the pass, kept for diagnosis under ``raw/<date>/<marketplace>/``; never fails the pass.

    ``raw/`` is beside the real location of the history file at
    *history_file*, as the pass lock is, so a pass through a linked history
    and one through its real path keep and prune the same pages. Each file
    name carries the pass's identifier, so a later pass on the same date (a
    manual catch-up) never replaces an earlier pass's pages.
    """

    def __init__(self, history_file: Path, today: date, pass_id: int) -> None:
        self._today = today
        self._pass_id = pass_id
        self.written = 0
        self.not_written = 0
        try:
            self._directory = pass_directory(history_file) / RAW_PAGES_DIRNAME
            # A link named ``raw`` may not lead page bodies into the checkout or the review page.
            self._usable = not location_refused(self._directory)
        except (RuntimeError, OSError):
            self._usable = False

    def prune(self) -> None:
        """Remove the date folders more than RAW_PAGES_KEPT_DAYS older than the pass's date.

        A symbolic link named like an old date is removed itself; what it points to is never followed.
        """
        if not self._usable:
            return
        try:
            folders = list(self._directory.iterdir())
        except OSError:
            return
        for folder in folders:
            if not _DATE_FOLDER.fullmatch(folder.name):
                continue
            try:
                age = (self._today - date.fromisoformat(folder.name)).days
            except ValueError:
                continue
            if age <= RAW_PAGES_KEPT_DAYS:
                continue
            if folder.is_symlink():
                folder.unlink(missing_ok=True)
            else:
                # A file named like a date is left: rmtree refuses it, and the error is ignored.
                shutil.rmtree(folder, ignore_errors=True)

    def write(self, listing: ListConfig, page_number: int, *, retry: bool, text: str, received: bytes) -> None:
        """Keep *text*, or the *received* bytes as they arrived when the body decoded to no text.

        A date or marketplace folder that leads into the checkout or the
        review page is not written, and a page's file is only ever created:
        an existing file or a link at its name is left as it is.
        """
        body = text.encode("utf-8") if text else received
        if not body:
            return
        if not (self._usable and _SAFE_NAME.fullmatch(listing.marketplace) and _SAFE_NAME.fullmatch(listing.list_id)):
            self.not_written += 1
            return
        name = f"{listing.list_id}-p{page_number}-pass{self._pass_id}{'-retry' if retry else ''}.html"
        folder = self._directory / self._today.isoformat() / listing.marketplace
        try:
            # Checked before the folders are made, so a linked one gets no folder made in the checkout either.
            if location_refused(folder):
                self.not_written += 1
                return
            folder.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(
                folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
            )
            with os.fdopen(descriptor, "wb") as file:
                file.write(body)
        except (OSError, RuntimeError, ValueError):
            self.not_written += 1
            return
        self.written += 1


def _utc(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def run_pass(
    settings: PassSettings,
    history: AmazonListHistory,
    *,
    today: date,
    now: Callable[[], datetime],
    fetch: Fetch,
    pause: Callable[[float], None] = default_pause,
    list_ids: Sequence[str] = (),
    scheduled: bool = False,
    monotonic: Callable[[], float] = time.monotonic,
) -> PassOutcome:
    """Read the missing lists and store each one whose two pages pass every check.

    *fetch* is the page-fetch function. *today* is the snapshot date, the
    machine's local date; *now* the capture time; *monotonic* the clock of
    the time allowance. A pass that selects a list is recorded in the
    history before its first request, with each list's outcome and its end;
    one that cannot be recorded raises :class:`HistoryError` before any
    request. The caller holds the pass lock.
    """
    selected, not_due, deferred = select_lists(settings, history, today, list_ids, scheduled=scheduled)
    if not selected:
        return PassOutcome((), {}, {}, tuple(listing.list_id for listing in not_due), ())
    pass_id = history.start_pass(today, _utc(now()), scheduled=scheduled)
    request = _Requests(settings, fetch, pause, monotonic)
    raw = _RawPages(history.path, today, pass_id)
    raw.prune()
    stored: dict[str, Snapshot] = {}
    failed: dict[str, str] = {}
    door_refusal: Mapping[str, str] = {}
    record_complete = True

    def fail(listing: ListConfig, reason_code: str) -> None:
        nonlocal record_complete
        failed[listing.list_id] = reason_code
        try:
            history.record_failure(pass_id, listing.marketplace, listing.list_id, reason_code)
        except HistoryError:
            record_complete = False

    try:
        for index, listing in enumerate(selected):
            if not amazon_list_page.has_rules(listing.marketplace):
                fail(listing, amazon_list_page.MARKETPLACE_UNSUPPORTED)
                continue
            captured_at = _utc(now())
            pages, door_refusal = _read_or_stop(settings, listing, request, raw)
            if isinstance(pages, str) and pages in _PASS_ENDING:
                # Every list not yet read fails as this one did, and no further request is made.
                for rest in selected[index:]:
                    fail(rest, pages)
                break
            if isinstance(pages, str):
                fail(listing, pages)
                continue
            snapshot = _snapshot(listing, today, captured_at, pages)
            try:
                history.append_snapshot(snapshot, pass_id=pass_id)
            except HistoryError as exc:
                fail(listing, exc.reason_code)
                continue
            stored[listing.list_id] = snapshot
    finally:
        try:
            history.end_pass(pass_id, _utc(now()))
        except HistoryError:
            record_complete = False
    return PassOutcome(
        requested=tuple(listing.list_id for listing in selected),
        stored=stored,
        failed=failed,
        not_due=tuple(listing.list_id for listing in not_due),
        left_for_next_pass=tuple(listing.list_id for listing in deferred),
        retry_used=request.retry_used,
        raw_pages_written=raw.written,
        raw_pages_not_written=raw.not_written,
        pass_record_complete=record_complete,
        web_door_refusal=door_refusal,
    )


def _read_or_stop(
    settings: PassSettings, listing: ListConfig, request: _Requests, raw: _RawPages
) -> tuple[list[amazon_list_page.ParsedPage] | str, Mapping[str, str]]:
    """:func:`_read_list`, or the reason code of a limit or a Web Door refusal, with the door's fields for a refusal."""
    try:
        return _read_list(settings, listing, request, raw), {}
    except _PassLimit as limit:
        return limit.reason_code, {}
    except web_door.WebDoorRefusal as refusal:
        return WEB_DOOR_REFUSED, _refusal_fields(refusal)


def _refusal_fields(refusal: web_door.WebDoorRefusal) -> dict[str, str]:
    """The door's reason code and Host Policy entry, for the pass's report."""
    entry = {"host_policy_entry": refusal.entry_id} if refusal.entry_id is not None else {}
    return {"web_door_reason_code": refusal.reason_code, **entry}


def _page_failure(body: str, recovered: str, response: Mapping[str, Any], url: str) -> tuple[str | None, bool]:
    """The reason code a page answer fails on, ``None`` for an answer to parse, and whether it may be retried.

    Any body read that is a refusal (:func:`amazon_list_page.is_refusal`) is
    ``amazon_refused``, whatever the status or truncation, and so is a
    compressed body cut short whose recovered text is one; that text is never
    read as a page. An empty body is no refusal: it is left to the status and
    truncation checks. A 5xx, no answer and a cut-off body are transient and
    may be retried; a refusal, any other status and a redirect are not. A
    request the fetch gave up (``abandoned``) may still be running, so it is
    never retried: ``amazon_refused`` when what it received is a refusal,
    otherwise ``amazon_request_abandoned``.
    """
    if amazon_list_page.is_refusal(body) or amazon_list_page.is_refusal(recovered):
        return amazon_list_page.REFUSED, False
    if response.get("abandoned") is True:
        return REQUEST_ABANDONED, False
    status = response.get("status")
    if status is None:
        return HTTP_FAILURE, True
    if isinstance(status, int) and not isinstance(status, bool) and 500 <= status <= 599:
        return HTTP_FAILURE, True
    if status != 200 or response.get("resolved_url") != url:
        return HTTP_FAILURE, False
    if response.get("truncated"):
        return TRUNCATED, True
    return None, False


def _read_list(
    settings: PassSettings, listing: ListConfig, request: _Requests, raw: _RawPages
) -> list[amazon_list_page.ParsedPage] | str:
    """Both pages of *listing*, or the reason code of the first that failed.

    A page whose answer is transient (:func:`_page_failure`) is requested once
    more, when the pass has not used its one retry and a request is left
    under the cap; otherwise the page keeps its own reason code. A complete empty page
    fails as ``amazon_malformed``. A category that ends on page 1 (fewer than
    50 embedded positions and no link to page 2) has no page 2, and none is
    requested. The list can change between its two requests, so an
    identifier that holds two of its positions fails it as
    ``amazon_list_shifted``.
    """
    pages: list[amazon_list_page.ParsedPage] = []
    for page_number in range(1, PAGES_PER_LIST + 1):
        url = settings.page_url(listing, page_number)
        retry = False
        while True:
            response = request(url, retry=retry)
            body, recovered = (
                text if isinstance(text, str) else "" for text in (response.get("body"), response.get("recovered_text"))
            )
            received = response.get("received_bytes")
            raw.write(
                listing,
                page_number,
                retry=retry,
                text=body or recovered,
                received=bytes(received) if isinstance(received, bytes | bytearray) else b"",
            )
            reason_code, transient = _page_failure(body, recovered, response, url)
            if not (transient and request.may_retry):
                break
            retry = True
        if reason_code is not None:
            return reason_code
        page = amazon_list_page.parse_page(
            body, marketplace=listing.marketplace, expected_heading=listing.heading, page_number=page_number
        )
        if isinstance(page, amazon_list_page.PageFailure):
            return page.reason_code
        pages.append(page)
        if len(page.positions) < amazon_list_page.POSITIONS_PER_PAGE:
            break
    identifiers = [position.identifier for page in pages for position in page.positions]
    if len(set(identifiers)) != len(identifiers):
        return LIST_SHIFTED
    return pages


def _snapshot(
    listing: ListConfig, today: date, captured_at: str, pages: Sequence[amazon_list_page.ParsedPage]
) -> Snapshot:
    cards = {card.rank: card for page in pages for card in page.cards}
    positions = []
    for position in (position for page in pages for position in page.positions):
        card = cards.get(position.rank)
        positions.append(
            StoredPosition(
                rank=position.rank,
                identifier=position.identifier,
                kind=position.kind,
                isbn13=position.isbn13,
                has_card=card is not None,
                title=card.title if card else None,
                author=card.author if card else None,
                rating=card.rating if card else None,
                ratings_count=card.ratings_count if card else None,
            )
        )
    return Snapshot(
        marketplace=listing.marketplace,
        list_id=listing.list_id,
        snapshot_date=today,
        category_number=listing.category_number,
        display_name=listing.display_name,
        captured_at_utc=captured_at,
        positions=tuple(positions),
    )


# --- The command ---------------------------------------------------------------------------


def pass_directory(history_file: Path) -> Path:
    """The directory of the history file's real location, where the pass lock and the raw pages are.

    A history reached through a symbolic link and the same file reached
    directly share one directory, so two passes cannot write one history at
    once and both keep their raw pages in one place.
    """
    return history_file.resolve().parent


def pass_lock_path(history_file: Path) -> Path:
    return pass_directory(history_file) / PASS_LOCK_FILENAME


def collect_amazon_lists_command(
    config_path: Path,
    *,
    list_ids: Sequence[str] = (),
    scheduled: bool = False,
    today: date | None = None,
    now: Callable[[], datetime] | None = None,
    fetch: Fetch | None = None,
    pause: Callable[[float], None] = default_pause,
    monotonic: Callable[[], float] = time.monotonic,
    code_passed: Callable[[], bool] | None = None,
) -> int:
    """Run one pass and print its counts, never a title or author.

    Returns 0 when a list was stored or no list was missing, and 2 when a
    list was missing and none was stored, or the pass could not start. A pass
    that finds another one running (the pass lock) makes no request: a manual
    one reports ``amazon_pass_in_progress`` and returns 2.

    A *scheduled* pass, started by the server's timer, reads only the lists of
    today's weekday. It makes no pass, prints one line and returns 0 on a
    weekday without lists, when a pass already started today (finished,
    failed or still running) or when another pass holds the lock. A scheduled
    pass that fails prints its stage and reason for the journal and sends
    nothing. *code_passed* is the run server's gate on new code (#1124): a
    scheduled pass on code that has not passed ``./scripts/check`` on this
    machine makes no request, prints one line and returns 0; ``None`` means
    no gate.

    *today*, *now*, *fetch*, *pause* and *monotonic* are seams for tests.
    """
    if scheduled and code_passed is not None and not code_passed():
        from autoscout.code_gate import AMAZON_SKIPPED_UNCHECKED_LINE

        print(AMAZON_SKIPPED_UNCHECKED_LINE)
        return 0
    day = today or date.today()
    try:
        return _collect(
            config_path,
            list_ids=list_ids,
            scheduled=scheduled,
            today=day,
            now=now or (lambda: datetime.now(UTC)),
            fetch=fetch,
            pause=pause,
            monotonic=monotonic,
        )
    except Exception as exc:
        if not scheduled:
            raise
        from autoscout.unexpected_error import emit_traceback

        emit_traceback(exc, STAGE_NAME)
        _print_failed_pass("unexpected_error")
        return 1


def _collect(
    config_path: Path,
    *,
    list_ids: Sequence[str],
    scheduled: bool,
    today: date,
    now: Callable[[], datetime],
    fetch: Fetch | None,
    pause: Callable[[float], None],
    monotonic: Callable[[], float],
) -> int:
    try:
        settings = load_settings(config_path)
        if scheduled and not any(listing.weekday == today.weekday() for listing in settings.lists):
            print(SCHEDULED_SKIP_NO_LISTS)
            return 0
        # The lock is taken before the history is opened: opening may wait on a pass writing it.
        history_file = check_location(history_path())
        with ExitStack() as stack:
            try:
                acquired = stack.enter_context(hold_pass_lock(pass_lock_path(history_file)))
            except (OSError, RuntimeError) as exc:
                # A lock that is a symbolic link is refused, and so is a history whose location cannot be resolved.
                raise HistoryError(UNUSABLE, f"the pass lock cannot be opened ({type(exc).__name__})") from exc
            if not acquired:
                if scheduled:
                    print(SCHEDULED_SKIP_RUNNING)
                    return 0
                return _failed(PASS_IN_PROGRESS, "another Amazon list pass is running", scheduled=False)
            history = AmazonListHistory(history_file)
            if scheduled and history.pass_started_on(today):
                print(SCHEDULED_SKIP_ATTEMPTED)
                return 0
            outcome = run_pass(
                settings,
                history,
                today=today,
                now=now,
                fetch=fetch or page_fetcher(settings),
                pause=pause,
                list_ids=list_ids,
                scheduled=scheduled,
                monotonic=monotonic,
            )
    except (AmazonListsConfigError, HistoryError) as exc:
        return _failed(exc.reason_code, str(exc), scheduled=scheduled)
    status = "nothing_missing" if outcome.nothing_missing else "stored" if outcome.stored else "not_stored"
    report = {"status": status, **outcome.counts()}
    report["failures"] = [{"list_id": list_id, "reason_code": code} for list_id, code in outcome.failed.items()]
    report.update(outcome.web_door_refusal)
    print(json.dumps(report, indent=2))
    if outcome.nothing_missing or outcome.stored:
        return 0
    if scheduled:
        _print_failed_pass(next(iter(outcome.failed.values()), "amazon_not_stored"))
    return 2


def _failed(reason_code: str, reason: str, *, scheduled: bool) -> int:
    print(json.dumps({"status": "failed", "reason_code": reason_code, "reason": reason}, indent=2))
    if scheduled:
        _print_failed_pass(reason_code)
    return 2


def _print_failed_pass(reason_code: str) -> None:
    from autoscout.operator_notice import failure_line

    print(failure_line(STAGE_NAME, reason_code))

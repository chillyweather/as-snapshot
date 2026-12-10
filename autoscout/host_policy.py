"""The Host Policy: the one table of each web host's terms for AutoScout (PRD #1386, #1388).

``configs/host-policy.json`` holds one entry per host, or per group of hosts
one site owner runs (every national Amazon site is one entry). An entry says
whether AutoScout may read the host at all (``access``), which paths it may
read (``allowed_paths``), the pause between any two requests to it whoever
sends them (``min_delay_seconds``), how many requests a window may hold
(``cap``), whether only the run server may read it (``run_server_only``), what
the host's robots file said when it was last read (``robots``), and why
(``basis``: the issue, ADR, permission or config note behind the entry).

An entry covers exact host names (``hosts``), a domain and all of its
subdomains (``domains``), or any host with a given DNS label (``labels``:
``amazon`` covers ``www.amazon.co.jp``, ``us.amazon.com`` and
``amazon.com.be``). A host resolves to its exact entry first, then to the
entry of its longest matching domain, then to a label's entry. A host no entry
covers is an unknown host: the Web Door allows it with the delay its caller
declares. Loopback hosts are never looked up. When two label entries match
one host, the label nearest the right end of the host name wins.

A URL's host is read the way the connection will read it (:func:`read_url`):
percent-decoded as urllib decodes it, without the port, IDNA-encoded as the
socket layer encodes it, lower-cased and without a trailing dot. A host that
does not then read as a plain host name or IP literal is unreadable.

The table opens no connection; the Web Door (``autoscout/web_door.py``) reads
it. A table that does not validate raises :class:`HostPolicyError`, naming
the entry and the field, and stops a weekly run at Stage 0.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from autoscout.repository_root import repository_root

POLICY_FILE_NAME = "host-policy.json"
# The checkout's own table, read through the repository root as every config is (#1159).
POLICY_PATH = repository_root() / "configs" / POLICY_FILE_NAME

# The Stage 0 reason code of a Host Policy file that is missing or does not validate.
HOST_POLICY_INVALID = "host_policy_invalid"

ALLOWED = "allowed"
REFUSED = "refused"

_TOP_LEVEL_FIELDS = frozenset({"format_version", "entries"})
FORMAT_VERSION = 1
_REQUIRED_FIELDS = frozenset({"id", "access", "min_delay_seconds", "basis"})
_OPTIONAL_FIELDS = frozenset({"hosts", "domains", "labels", "allowed_paths", "cap", "run_server_only", "robots"})
_CAP_FIELDS = frozenset({"requests", "window_seconds"})
_ROBOTS_FIELDS = frozenset({"read_on", "says"})
_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")
_ID_MAX_LENGTH = 40


class HostPolicyError(ValueError):
    """The Host Policy file is missing, unreadable or does not validate; the message names the entry and field."""


@dataclass(frozen=True)
class Cap:
    """At most *requests* requests to the entry in any *window_seconds*."""

    requests: int
    window_seconds: float


@dataclass(frozen=True)
class RobotsReading:
    """What the host's robots file said on the day it was read."""

    read_on: str
    says: str


@dataclass(frozen=True)
class HostPolicyEntry:
    """One host's, or one site owner's, terms for AutoScout."""

    id: str
    hosts: tuple[str, ...]
    domains: tuple[str, ...]
    labels: tuple[str, ...]
    access: str
    # ``None``: every path. Otherwise a path must match one pattern in full.
    allowed_paths: tuple[re.Pattern[str], ...] | None
    min_delay_seconds: float
    cap: Cap | None
    run_server_only: bool
    robots: RobotsReading | None
    basis: str

    @property
    def refused(self) -> bool:
        return self.access == REFUSED

    def allows_path(self, path: str) -> bool:
        """Whether a request to *path* (the URL's path; empty is ``/``) is within the entry's paths."""
        if self.allowed_paths is None:
            return True
        return any(pattern.fullmatch(path or "/") for pattern in self.allowed_paths)


@dataclass(frozen=True)
class HostPolicy:
    """The validated table, with a lookup from a host to its entry."""

    entries: tuple[HostPolicyEntry, ...]

    def __post_init__(self) -> None:
        _check_overlaps(self.entries)

    def entry_for_host(self, host: str) -> HostPolicyEntry | None:
        """The entry covering *host*, or ``None`` for an unknown host (or a loopback one)."""
        name = normalized_host(host)
        if not name or is_loopback(name):
            return None
        return self._by_host.get(name) or self._by_domain(name) or self._by_label(name)

    def entry_for_url(self, url: str) -> HostPolicyEntry | None:
        """The entry covering the host of *url*, or ``None`` for an unknown host."""
        return self.entry_for_host(url_host(url))

    @functools.cached_property
    def _by_host(self) -> dict[str, HostPolicyEntry]:
        return {host: entry for entry in self.entries for host in entry.hosts}

    def _by_domain(self, name: str) -> HostPolicyEntry | None:
        matches = [
            (len(domain), entry)
            for entry in self.entries
            for domain in entry.domains
            if name == domain or name.endswith("." + domain)
        ]
        return max(matches, key=lambda match: match[0])[1] if matches else None

    @functools.cached_property
    def _labels(self) -> dict[str, HostPolicyEntry]:
        return {label: entry for entry in self.entries for label in entry.labels}

    def _by_label(self, name: str) -> HostPolicyEntry | None:
        """The entry of the label nearest the right end of *name*."""
        return next((self._labels[label] for label in reversed(name.split(".")) if label in self._labels), None)


def normalized_host(host: str) -> str:
    """*host* without case and without a trailing dot."""
    return host.strip().casefold().rstrip(".")


# ── Reading a URL as the connection will ──────────────────────────────────

WEB_SCHEMES = frozenset({"http", "https"})
_HOST_NAME = re.compile(r"[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?(?:\.[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?)*")


class UnreadableUrl(ValueError):
    """A URL whose scheme or host cannot be read as the connection would read it."""


class UnsupportedScheme(UnreadableUrl):
    """A URL whose scheme is not http or https."""


@dataclass(frozen=True)
class UrlReading:
    """A URL as its connection reads it: the scheme, the host it connects to, and the path."""

    scheme: str
    host: str
    path: str


def read_url(url: str) -> UrlReading:
    """Read *url* as urllib and the socket layer will; raises :class:`UnreadableUrl` (or :class:`UnsupportedScheme`)."""
    # Imported here: the agent hook loads this module on every shell command, and most name no URL (#1396).
    from urllib.request import Request

    try:
        request = Request(url)
    except ValueError as exc:
        raise UnreadableUrl(f"{url!r} is not a URL: {exc}") from None
    if request.type not in WEB_SCHEMES:
        raise UnsupportedScheme(f"the scheme {request.type!r} is not http or https")
    host = connection_host(request.host)
    try:
        path = urlsplit(request.full_url).path
    except ValueError as exc:
        raise UnreadableUrl(f"{url!r} is not a URL: {exc}") from None
    return UrlReading(request.type, host, path)


def connection_host(netloc: str) -> str:
    """The host a connection to the (already percent-decoded) *netloc* reaches; raises :class:`UnreadableUrl`."""
    if not netloc or "@" in netloc or "\\" in netloc or "%" in netloc:
        raise UnreadableUrl(f"the host {netloc!r} is not a plain host name")
    if any(character.isspace() or unicodedata.category(character) == "Cc" for character in netloc):
        raise UnreadableUrl(f"the host {netloc!r} holds a space or a control character")
    host, port = netloc, ""
    colon, bracket = netloc.rfind(":"), netloc.rfind("]")
    if colon > bracket:
        host, port = netloc[:colon], netloc[colon + 1 :]
    if port and not port.isdigit():
        raise UnreadableUrl(f"the port of {netloc!r} is not a number")
    if host.startswith("[") and host.endswith("]"):
        try:
            return ipaddress.IPv6Address(host[1:-1]).compressed
        except ValueError:
            raise UnreadableUrl(f"the host {netloc!r} is not an IP literal") from None
    try:
        name = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        raise UnreadableUrl(f"the host {netloc!r} is not a valid international host name") from None
    if not _HOST_NAME.fullmatch(name):
        raise UnreadableUrl(f"the host {netloc!r} is not a plain host name")
    return name


def url_host(url: str) -> str:
    """The host a connection to *url* reaches; ``""`` when it cannot be read."""
    try:
        return read_url(url).host
    except UnreadableUrl:
        return ""


def is_loopback(host: str) -> bool:
    """Whether *host* is this machine: ``localhost``, 127.0.0.0/8 or ``::1``."""
    name = normalized_host(host)
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name.strip("[]")).is_loopback
    except ValueError:
        return False


# ── Validation ────────────────────────────────────────────────────────────


def parse_policy(document: Any) -> HostPolicy:
    """Validate a Host Policy document (the parsed JSON) and build the table; raises :class:`HostPolicyError`."""
    if not isinstance(document, Mapping):
        raise HostPolicyError("the Host Policy must be a JSON object")
    unknown = sorted(set(document) - _TOP_LEVEL_FIELDS)
    if unknown:
        raise HostPolicyError(f"the Host Policy has unknown fields: {', '.join(unknown)}")
    if document.get("format_version") != FORMAT_VERSION:
        raise HostPolicyError(f"the Host Policy format_version must be {FORMAT_VERSION}")
    raw_entries = document.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise HostPolicyError("the Host Policy entries must be a non-empty list")
    return HostPolicy(tuple(_entry(raw, index) for index, raw in enumerate(raw_entries)))


def load_policy(path: Path | None = None) -> HostPolicy:
    """Read and validate the Host Policy file at *path* (the committed one by default); raises :class:`HostPolicyError`.

    Stage 0 reads the file afresh on every run; the Web Door uses :func:`committed_policy`.
    """
    path = POLICY_PATH if path is None else path
    try:
        document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_without_duplicate_keys)
    except FileNotFoundError:
        raise HostPolicyError(f"the Host Policy file {path.name} is missing") from None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise HostPolicyError(f"the Host Policy file {path.name} cannot be read: {exc}") from None
    return parse_policy(document)


def _without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object, refusing a key given twice: the later value would silently win."""
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise HostPolicyError(f"the Host Policy gives the key {key!r} twice in one object")
        document[key] = value
    return document


@functools.cache
def committed_policy() -> HostPolicy:
    """The committed ``configs/host-policy.json``, validated once per process."""
    return load_policy()


def capped_entry_for_url(url: str) -> HostPolicyEntry | None:
    """The committed entry covering *url* when it has a cap (Amazon), else ``None`` (#1393).

    A source on such an entry is not retried by the capture's retry pass: a
    retry would spend requests the entry's other sources need.
    """
    entry = committed_policy().entry_for_url(url)
    return entry if entry is not None and entry.cap is not None else None


def _entry(raw: Any, index: int) -> HostPolicyEntry:
    if not isinstance(raw, Mapping):
        raise HostPolicyError(f"Host Policy entry {index + 1} must be an object")
    entry_id = raw.get("id")
    if not isinstance(entry_id, str) or len(entry_id) > _ID_MAX_LENGTH or not _ID.fullmatch(entry_id):
        raise HostPolicyError(f"Host Policy entry {index + 1}: id must be a short kebab-case name")
    fail = _Failure(entry_id)
    nulls = sorted(field for field, value in raw.items() if value is None)
    if nulls:
        raise fail(nulls[0], "must not be null; leave an optional field out instead")
    unknown = sorted(set(raw) - _REQUIRED_FIELDS - _OPTIONAL_FIELDS)
    if unknown:
        raise fail(unknown[0], "is not a Host Policy field")
    missing = sorted(_REQUIRED_FIELDS - set(raw))
    if missing:
        raise fail(missing[0], "is required")
    access = raw["access"]
    if access not in (ALLOWED, REFUSED):
        raise fail("access", f'must be "{ALLOWED}" or "{REFUSED}"')
    hosts = _names(raw, "hosts", _HOST, fail)
    domains = _names(raw, "domains", _HOST, fail)
    labels = _names(raw, "labels", _LABEL, fail)
    if not (hosts or domains or labels):
        raise fail("hosts", "the entry covers nothing: give hosts, domains or labels")
    if "allowed_paths" in raw and access == REFUSED:
        raise fail("allowed_paths", "is only for an allowed entry")
    return HostPolicyEntry(
        id=entry_id,
        hosts=hosts,
        domains=domains,
        labels=labels,
        access=access,
        allowed_paths=_paths(raw, fail),
        min_delay_seconds=_seconds(raw["min_delay_seconds"], "min_delay_seconds", fail),
        cap=_cap(raw.get("cap"), fail),
        run_server_only=_flag(raw, "run_server_only", fail),
        robots=_robots(raw.get("robots"), fail),
        basis=_text(raw["basis"], "basis", fail),
    )


@dataclass(frozen=True)
class _Failure:
    entry_id: str

    def __call__(self, field: str, problem: str) -> HostPolicyError:
        return HostPolicyError(f"Host Policy entry {self.entry_id!r}: {field} {problem}")


def _names(raw: Mapping[str, Any], field: str, shape: re.Pattern[str], fail: _Failure) -> tuple[str, ...]:
    if field not in raw:
        return ()
    values = raw[field]
    if not isinstance(values, list) or not values:
        raise fail(field, "must be a non-empty list of names")
    names = []
    for value in values:
        if not isinstance(value, str) or not shape.fullmatch(normalized_host(value)):
            raise fail(field, f"holds {value!r}, which is not a lower-case host name or label")
        names.append(normalized_host(value))
    if len(set(names)) != len(names):
        raise fail(field, "names one value twice")
    return tuple(names)


def _paths(raw: Mapping[str, Any], fail: _Failure) -> tuple[re.Pattern[str], ...] | None:
    if "allowed_paths" not in raw:
        return None
    values = raw["allowed_paths"]
    if not isinstance(values, list) or not values:
        raise fail("allowed_paths", "must be a non-empty list of regular expressions")
    patterns = []
    for value in values:
        if not isinstance(value, str) or not value:
            raise fail("allowed_paths", f"holds {value!r}, which is not a regular expression")
        try:
            patterns.append(re.compile(value))
        except re.error as exc:
            raise fail("allowed_paths", f"pattern {value!r} does not compile: {exc}") from None
    return tuple(patterns)


def _seconds(value: Any, field: str, fail: _Failure, *, positive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value != value:
        raise fail(field, "must be a number of seconds")
    if value < 0 or (positive and value == 0):
        raise fail(field, "must be more than zero" if positive else "must be zero or more")
    return float(value)


def _cap(value: Any, fail: _Failure) -> Cap | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != _CAP_FIELDS:
        raise fail("cap", 'must be {"requests": <int>, "window_seconds": <number>}')
    requests = value["requests"]
    if isinstance(requests, bool) or not isinstance(requests, int) or requests < 1:
        raise fail("cap.requests", "must be a positive integer")
    return Cap(requests, _seconds(value["window_seconds"], "cap.window_seconds", fail, positive=True))


def _flag(raw: Mapping[str, Any], field: str, fail: _Failure) -> bool:
    value = raw.get(field, False)
    if not isinstance(value, bool):
        raise fail(field, "must be true or false")
    return value


def _robots(value: Any, fail: _Failure) -> RobotsReading | None:
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != _ROBOTS_FIELDS:
        raise fail("robots", 'must be {"read_on": "YYYY-MM-DD", "says": "..."}')
    read_on = value["read_on"]
    try:
        date.fromisoformat(read_on if isinstance(read_on, str) else "")
    except ValueError:
        raise fail("robots.read_on", "must be a date, YYYY-MM-DD") from None
    return RobotsReading(read_on, _text(value["says"], "robots.says", fail))


def _text(value: Any, field: str, fail: _Failure) -> str:
    if not isinstance(value, str) or not value.strip():
        raise fail(field, "must be non-empty text")
    return value


def _check_overlaps(entries: tuple[HostPolicyEntry, ...]) -> None:
    """Two entries never share an id, nor claim the same exact host, domain or label."""
    claimed: dict[tuple[str, str], int] = {}
    for index, entry in enumerate(entries):
        claims = [("id", entry.id)]
        claims += [("hosts", name) for name in entry.hosts]
        claims += [("domains", name) for name in entry.domains]
        claims += [("labels", name) for name in entry.labels]
        for claim in claims:
            earlier = claimed.setdefault(claim, index)
            if earlier != index:
                field, name = claim
                raise HostPolicyError(
                    f"Host Policy entry {entry.id!r}: {field} {name!r} is already claimed by {entries[earlier].id!r}"
                )


__all__ = [
    "ALLOWED",
    "HOST_POLICY_INVALID",
    "POLICY_FILE_NAME",
    "POLICY_PATH",
    "REFUSED",
    "WEB_SCHEMES",
    "Cap",
    "HostPolicy",
    "HostPolicyEntry",
    "HostPolicyError",
    "RobotsReading",
    "UnreadableUrl",
    "UnsupportedScheme",
    "UrlReading",
    "capped_entry_for_url",
    "committed_policy",
    "connection_host",
    "is_loopback",
    "load_policy",
    "normalized_host",
    "parse_policy",
    "read_url",
    "url_host",
]

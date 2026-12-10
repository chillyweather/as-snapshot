"""A filtering forward proxy for one OpenCode CLI call (Issue #1065).

The model has no tool that takes a URL: the OpenCode CLI call allows web
search alone.  OpenCode's own traffic, to OpenCode Go and to Exa, goes
through this proxy as a second layer, through ``HTTPS_PROXY`` and
``HTTP_PROXY``.  Its limit: OpenCode 2.4.2 adds ``127.0.0.1``,
``localhost`` and ``::1`` to ``NO_PROXY`` at startup, so a request to
loopback never reaches it.  A global address of the host itself (its own
public IPv6 address, or the router's WAN address) also counts as public.

- ``CONNECT host:port`` opens a tunnel (HTTPS), and an absolute-URI request
  (``GET http://host/path HTTP/1.1``) is forwarded once (plain HTTP).
- Only ports 80 and 443 are allowed.
- The proxy resolves the host itself and refuses (403, then closes) when any
  resolved address is not globally routable: loopback, private, link-local,
  shared (CGNAT 100.64/10), multicast, reserved, unspecified, and their
  IPv4-mapped IPv6 forms.  It then connects to an address it checked,
  never to a second lookup, so a DNS answer that changes in between cannot
  swap the target.
- The number of connections, the idle time and the size of a request head
  are bounded.  A refusal is recorded as the host and the reason, never a
  body.
"""

from __future__ import annotations

import ipaddress
import select
import socket
import threading
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

ALLOWED_PORTS = (80, 443)
MAX_CONNECTIONS = 32
IDLE_TIMEOUT_SECONDS = 60.0
MAX_HEAD_BYTES = 16 * 1024
# The refusals kept for the call's diagnostics.
MAX_REFUSALS_KEPT = 20
_CONNECT_TIMEOUT_SECONDS = 15.0
_CHUNK_BYTES = 65_536

Resolver = Callable[[str, int], list[str]]
Connector = Callable[[str, int, float], socket.socket]


class EgressProxyError(Exception):
    """The proxy could not start."""


def resolve_host(host: str, port: int) -> list[str]:
    """Return every address *host* resolves to, in the resolver's order, each once."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in infos))


def connect_address(address: str, port: int, timeout: float) -> socket.socket:
    """Connect to one already-checked address; never resolves a name."""
    return socket.create_connection((address, port), timeout=timeout)


def refusal_reason(address: str) -> str:
    """Return why *address* may not be reached, or ``""`` when it is globally routable."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return "not an IP address"
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped or ip.sixtofour
        if mapped is not None:
            reason = refusal_reason(str(mapped))
            return f"embeds {mapped}: {reason}" if reason else ""
    for name in ("loopback", "private", "link_local", "multicast", "reserved", "unspecified"):
        if getattr(ip, f"is_{name}"):
            return name.replace("_", "-")
    if not ip.is_global:
        return "not globally routable"
    return ""


@dataclass(frozen=True)
class _Target:
    host: str
    port: int


class _Refused(Exception):
    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


class EgressProxy:
    """One proxy on ``127.0.0.1`` with an ephemeral port; ``start()``, then ``stop()``.

    ``resolver(host, port)`` and ``connector(address, port, timeout)`` are
    the seams tests use, so no test reaches the network.
    """

    def __init__(
        self,
        *,
        resolver: Resolver = resolve_host,
        connector: Connector = connect_address,
        allowed_ports: tuple[int, ...] = ALLOWED_PORTS,
        max_connections: int = MAX_CONNECTIONS,
        idle_timeout: float = IDLE_TIMEOUT_SECONDS,
        max_head_bytes: int = MAX_HEAD_BYTES,
    ) -> None:
        self._resolver = resolver
        self._connector = connector
        self._allowed_ports = allowed_ports
        self._idle_timeout = idle_timeout
        self._max_head_bytes = max_head_bytes
        self._slots = threading.BoundedSemaphore(max_connections)
        self._lock = threading.Lock()
        self._sockets: set[socket.socket] = set()
        self._listener: socket.socket | None = None
        self._stopped = threading.Event()
        self.refusals: list[str] = []

    @property
    def url(self) -> str:
        if self._listener is None:
            raise EgressProxyError("the proxy is not running")
        host, port = self._listener.getsockname()[:2]
        return f"http://{host}:{port}"

    def start(self) -> EgressProxy:
        try:
            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(64)
        except OSError as exc:
            raise EgressProxyError(f"the egress proxy could not start: {type(exc).__name__}") from exc
        self._listener = listener
        threading.Thread(target=self._accept, daemon=True, name="autoscout-egress-proxy").start()
        return self

    def stop(self) -> None:
        self._stopped.set()
        if self._listener is not None:
            _close(self._listener)
        with self._lock:
            live = list(self._sockets)
        for sock in live:
            _close(sock)

    def __enter__(self) -> EgressProxy:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def _accept(self) -> None:
        assert self._listener is not None
        while not self._stopped.is_set():
            try:
                client, _address = self._listener.accept()
            except OSError:
                return
            if not self._slots.acquire(blocking=False):
                _reply(client, 503, "too many connections")
                _close(client)
                continue
            self._track(client)
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _track(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.add(sock)

    def _untrack(self, sock: socket.socket) -> None:
        with self._lock:
            self._sockets.discard(sock)
        _close(sock)

    def _refuse(self, target: str, reason: str) -> None:
        line = f"egress proxy refused {target[:200]}: {reason}"
        with self._lock:
            if len(self.refusals) < MAX_REFUSALS_KEPT:
                self.refusals.append(line)

    def _serve(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        try:
            client.settimeout(self._idle_timeout)
            head, rest = self._read_head(client)
            method, target, version, header_lines = _parse_head(head)
            if method == "CONNECT":
                parsed = _authority(target)
                upstream = self._open(parsed)
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if rest:
                    upstream.sendall(rest)
            else:
                parsed, path = _absolute(target)
                upstream = self._open(parsed)
                upstream.sendall(_forward_head(method, path, version, header_lines, parsed) + rest)
            self._pipe(client, upstream)
        except _Refused as refused:
            _reply(client, refused.status, refused.reason)
        except (OSError, ValueError):
            pass
        finally:
            if upstream is not None:
                self._untrack(upstream)
            self._untrack(client)
            self._slots.release()

    def _read_head(self, client: socket.socket) -> tuple[bytes, bytes]:
        data = b""
        while b"\r\n\r\n" not in data:
            if len(data) > self._max_head_bytes:
                raise _Refused(431, "request head too large")
            chunk = client.recv(4096)
            if not chunk:
                raise _Refused(400, "incomplete request head")
            data += chunk
        head, _sep, rest = data.partition(b"\r\n\r\n")
        if len(head) > self._max_head_bytes:
            raise _Refused(431, "request head too large")
        return head, rest

    def _open(self, target: _Target) -> socket.socket:
        label = f"{target.host}:{target.port}"
        if target.port not in self._allowed_ports:
            self._refuse(label, "port not allowed")
            raise _Refused(403, "port not allowed")
        try:
            addresses = self._resolver(target.host, target.port)
        except (OSError, UnicodeError) as exc:
            self._refuse(label, f"does not resolve ({type(exc).__name__})")
            raise _Refused(502, "the host does not resolve") from exc
        if not addresses:
            self._refuse(label, "does not resolve")
            raise _Refused(502, "the host does not resolve")
        for address in addresses:
            reason = refusal_reason(address)
            if reason:
                self._refuse(label, f"resolves to {address} ({reason})")
                raise _Refused(403, "the target is not a public address")
        last: OSError | None = None
        for address in addresses:
            try:
                upstream = self._connector(address, target.port, _CONNECT_TIMEOUT_SECONDS)
            except OSError as exc:
                last = exc
                continue
            self._track(upstream)
            upstream.settimeout(self._idle_timeout)
            return upstream
        raise _Refused(502, f"could not connect ({type(last).__name__ if last else 'no address'})")

    def _pipe(self, client: socket.socket, upstream: socket.socket) -> None:
        sockets = [client, upstream]
        while not self._stopped.is_set():
            readable, _w, _x = select.select(sockets, [], [], self._idle_timeout)
            if not readable:
                return
            for source in readable:
                data = source.recv(_CHUNK_BYTES)
                if not data:
                    return
                (upstream if source is client else client).sendall(data)


def _parse_head(head: bytes) -> tuple[str, str, str, list[str]]:
    try:
        text = head.decode("latin-1")
    except UnicodeDecodeError as exc:
        raise _Refused(400, "unreadable request head") from exc
    lines = text.split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) != 3 or not parts[2].startswith("HTTP/"):
        raise _Refused(400, "malformed request line")
    method, target, version = parts
    return method.upper(), target, version, lines[1:]


def _authority(target: str) -> _Target:
    """The ``host:port`` of a CONNECT request; an IPv6 host comes in brackets."""
    host, sep, port = target.rpartition(":")
    if not sep or not port.isdigit():
        raise _Refused(400, "CONNECT needs host:port")
    host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if not host or any(char in host for char in "/@\\ \t"):
        raise _Refused(400, "malformed CONNECT host")
    return _Target(host, int(port))


def _absolute(target: str) -> tuple[_Target, str]:
    """The host, port and origin-form path of an absolute-URI HTTP request."""
    try:
        parts = urlsplit(target)
        port = parts.port
    except ValueError as exc:
        raise _Refused(400, "malformed request URL") from exc
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        raise _Refused(400, "only absolute http:// URLs are proxied")
    path = parts.path or "/"
    if parts.query:
        path += f"?{parts.query}"
    return _Target(parts.hostname, port if port is not None else 80), path


_HOP_HEADERS = ("proxy-connection", "proxy-authorization", "connection", "keep-alive")


def _forward_head(method: str, path: str, version: str, header_lines: list[str], target: _Target) -> bytes:
    """The request head sent upstream: origin form, proxy headers dropped, one request per connection."""
    kept = [line for line in header_lines if line.split(":", 1)[0].strip().lower() not in _HOP_HEADERS]
    if not any(line.split(":", 1)[0].strip().lower() == "host" for line in kept):
        default = target.port == 80
        kept.insert(0, f"Host: {target.host}" + ("" if default else f":{target.port}"))
    lines = [f"{method} {path} {version}", *kept, "Connection: close"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")


def _reply(client: socket.socket, status: int, reason: str) -> None:
    body = reason.encode("ascii", errors="replace")
    head = f"HTTP/1.1 {status} {reason}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    try:
        client.sendall(head.encode("ascii", errors="replace") + body)
    except OSError:
        pass


def _close(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


__all__ = [
    "ALLOWED_PORTS",
    "EgressProxy",
    "EgressProxyError",
    "connect_address",
    "refusal_reason",
    "resolve_host",
]

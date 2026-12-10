"""Issue #1065: the egress proxy every OpenCode CLI call goes through.

The proxy runs on 127.0.0.1 for real; the name resolution and the upstream
connection go through injected seams, so a "public" name maps to a
documentation address and the connection lands on a local test server.
Nothing reaches the network.
"""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from autoscout.egress_proxy import EgressProxy
from autoscout.egress_proxy import refusal_reason

PUBLIC = "93.184.216.34"


@pytest.mark.parametrize(
    ("address", "refused"),
    [
        ("127.0.0.1", True),
        ("10.1.2.3", True),
        ("172.16.0.1", True),
        ("172.31.255.255", True),
        ("192.168.1.1", True),
        ("100.64.0.1", True),
        ("100.127.255.254", True),
        ("169.254.169.254", True),
        ("0.0.0.0", True),
        ("224.0.0.1", True),
        ("240.0.0.1", True),
        ("::1", True),
        ("::", True),
        ("fe80::1", True),
        ("fc00::1", True),
        ("::ffff:127.0.0.1", True),
        ("::ffff:192.168.1.1", True),
        ("2002:7f00:1::", True),
        ("not-an-address", True),
        (PUBLIC, False),
        ("100.128.0.1", False),
        ("2606:4700:4700::1111", False),
    ],
)
def test_only_globally_routable_addresses_are_allowed(address: str, refused: bool) -> None:
    assert bool(refusal_reason(address)) is refused


class Upstream:
    """A local server standing in for the public host: records what it got, answers once per connection."""

    def __init__(self, answer: bytes) -> None:
        self.answer = answer
        self.received: list[bytes] = []
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data and not data.endswith(b"ping"):
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                self.received.append(data)
                conn.sendall(self.answer)


class Seams:
    def __init__(self, names: dict[str, list[str]], upstream: Upstream) -> None:
        self.names = names
        self.upstream = upstream
        self.resolved: list[tuple[str, int]] = []
        self.connected: list[tuple[str, int]] = []

    def resolve(self, host: str, port: int) -> list[str]:
        self.resolved.append((host, port))
        if host not in self.names:
            raise OSError("no such name")
        return self.names[host]

    def connect(self, address: str, port: int, timeout: float) -> socket.socket:
        self.connected.append((address, port))
        return socket.create_connection(("127.0.0.1", self.upstream.port), timeout=timeout)


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    server = Upstream(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\npong")
    yield server
    server.listener.close()


@pytest.fixture
def seams(upstream: Upstream) -> Seams:
    return Seams(
        {
            "public.example": [PUBLIC],
            "sneaky.example": ["127.0.0.1"],
            "mixed.example": [PUBLIC, "192.168.1.1"],
            "mapped.example": ["::ffff:10.0.0.1"],
            "lenovo": ["100.101.102.103"],
        },
        upstream,
    )


@pytest.fixture
def proxy(seams: Seams) -> Iterator[EgressProxy]:
    running = EgressProxy(resolver=seams.resolve, connector=seams.connect, idle_timeout=5).start()
    yield running
    running.stop()


def _exchange(proxy: EgressProxy, request: bytes, then: bytes = b"") -> bytes:
    port = int(proxy.url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(request)
        if then:
            first = client.recv(4096)
            client.sendall(then)
            rest = b""
            while chunk := client.recv(4096):
                rest += chunk
            return first + rest
        data = b""
        while chunk := client.recv(4096):
            data += chunk
        return data


def test_the_proxy_listens_on_loopback_with_an_ephemeral_port(proxy: EgressProxy) -> None:
    assert proxy.url.startswith("http://127.0.0.1:")


def test_connect_tunnels_to_the_checked_address(proxy: EgressProxy, seams: Seams, upstream: Upstream) -> None:
    reply = _exchange(proxy, b"CONNECT public.example:443 HTTP/1.1\r\nHost: public.example:443\r\n\r\n", b"ping")

    assert reply.startswith(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    assert reply.endswith(b"pong")
    assert upstream.received == [b"ping"]
    # One lookup, and the connection goes to the address that lookup returned.
    assert seams.resolved == [("public.example", 443)]
    assert seams.connected == [(PUBLIC, 443)]
    assert proxy.refusals == []


def test_plain_http_is_forwarded_in_origin_form_without_proxy_headers(proxy: EgressProxy, upstream: Upstream) -> None:
    reply = _exchange(
        proxy,
        b"GET http://public.example/books?q=1 HTTP/1.1\r\nHost: public.example\r\n"
        b"Proxy-Connection: keep-alive\r\nAccept: */*\r\n\r\n",
    )

    assert reply.endswith(b"pong")
    sent = upstream.received[0].decode("latin-1")
    assert sent.startswith("GET /books?q=1 HTTP/1.1\r\n")
    assert "Host: public.example\r\n" in sent
    assert "Connection: close\r\n" in sent
    assert "Proxy-Connection" not in sent


@pytest.mark.parametrize(
    ("request_bytes", "reason"),
    [
        (b"CONNECT sneaky.example:443 HTTP/1.1\r\n\r\n", "resolves to 127.0.0.1 (loopback)"),
        (b"CONNECT mixed.example:443 HTTP/1.1\r\n\r\n", "resolves to 192.168.1.1 (private)"),
        (b"CONNECT mapped.example:443 HTTP/1.1\r\n\r\n", "resolves to ::ffff:10.0.0.1"),
        (b"CONNECT lenovo:8899 HTTP/1.1\r\n\r\n", "port not allowed"),
        (b"CONNECT lenovo:443 HTTP/1.1\r\n\r\n", "resolves to 100.101.102.103 (not globally routable)"),
        (b"CONNECT public.example:8899 HTTP/1.1\r\n\r\n", "port not allowed"),
        (b"GET http://sneaky.example/ HTTP/1.1\r\nHost: sneaky.example\r\n\r\n", "loopback"),
        (b"GET http://public.example:22/ HTTP/1.1\r\n\r\n", "port not allowed"),
    ],
)
def test_private_targets_and_other_ports_are_refused(
    proxy: EgressProxy, seams: Seams, request_bytes: bytes, reason: str
) -> None:
    reply = _exchange(proxy, request_bytes)

    assert reply.startswith(b"HTTP/1.1 403 ")
    assert seams.connected == []
    assert len(proxy.refusals) == 1
    assert reason in proxy.refusals[0]


def test_literal_private_addresses_are_resolved_and_refused_too(upstream: Upstream) -> None:
    connected: list[Any] = []

    def connect(address: str, port: int, timeout: float) -> socket.socket:
        connected.append(address)
        raise OSError("must not connect")

    with EgressProxy(connector=connect, idle_timeout=5) as running:
        for target in (b"127.0.0.1:443", b"[::1]:443", b"192.168.1.1:443", b"2130706433:443", b"0:443"):
            reply = _exchange(running, b"CONNECT " + target + b" HTTP/1.1\r\n\r\n")
            assert reply.startswith(b"HTTP/1.1 403 "), target
    assert connected == []


def test_an_oversized_request_head_is_refused(seams: Seams) -> None:
    with EgressProxy(resolver=seams.resolve, connector=seams.connect, max_head_bytes=256, idle_timeout=5) as running:
        reply = _exchange(running, b"GET http://public.example/ HTTP/1.1\r\nX: " + b"a" * 2048 + b"\r\n\r\n")

    assert reply.startswith(b"HTTP/1.1 431 ")
    assert seams.connected == []


def test_connections_over_the_bound_are_turned_away(seams: Seams) -> None:
    with EgressProxy(resolver=seams.resolve, connector=seams.connect, max_connections=1, idle_timeout=5) as running:
        port = int(running.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            # The first connection holds the only slot while it sends nothing.
            reply = _exchange(running, b"CONNECT public.example:443 HTTP/1.1\r\n\r\n")

    assert reply.startswith(b"HTTP/1.1 503 ")


def test_an_idle_client_is_dropped(seams: Seams) -> None:
    with EgressProxy(resolver=seams.resolve, connector=seams.connect, idle_timeout=0.5) as running:
        port = int(running.url.rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            assert client.recv(4096) == b""

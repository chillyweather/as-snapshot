"""Issue #1338: a HEAD refused with 403 or 405 is followed by the probe's one GET.

Smithsonian's Cloudflare edge answers HEAD with 403 for every client and GET
with 200. A HEAD refusal says nothing about GET, so the probe sends its one
plain GET and judges the candidate by it. Each method is sent at most once.
A GET refused in turn still rejects with the #1247 diagnostics; a refusal of
the HEAD alone never claims the client's TLS fingerprint as the cause.

The fallback GET follows no redirect (review round 1): a 3xx is the GET's own
answer, judged as it is, never a second GET to the URL it names. Nor does the
HEAD (review round 2): a redirected HEAD is reported with its target, which the
operator probes instead, and it is never a reason for the fallback GET.
"""

from __future__ import annotations

import json
import threading
from email.message import Message
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from pathlib import Path
from typing import Any
from typing import ClassVar
from urllib.error import HTTPError

import pytest

from autoscout.client_stack import CLIENT_TLS_FIELD
from autoscout.client_stack import FIRST_REQUEST_FIELD
from autoscout.client_stack import FIRST_REQUEST_REFUSAL_HINT
from autoscout.client_stack import client_tls
from autoscout.source_probe import read_source_candidate_ledger
from autoscout.source_probe import run_source_candidate_probe
from tests.door_fakes import DoorSeam

URL = "https://example.test/best-books"


def _page() -> bytes:
    items = "".join(
        f'<li><a href="{URL}/book-{index}">Book {index}</a><span class="author">By: Jane Author</span></li>'
        for index in range(1, 3)
    )
    return f"<html><body><h1>Best books</h1><ul>{items}</ul></body></html>".encode()


class _Response:
    def __init__(self, body: bytes) -> None:
        self.status = 200
        self.url = URL
        self.headers = Message()
        self._body = body

    def geturl(self) -> str:
        return self.url

    def read(self, size: int) -> bytes:
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def close(self) -> None:
        return None


class _Opener:
    """Answers each method with its planned status; counts every request."""

    def __init__(self, head: int, get: int | None) -> None:
        self.statuses = {"HEAD": head, "GET": get}
        self.calls: list[str] = []

    def __call__(self, request: Any, timeout: float) -> Any:
        method = request.get_method()
        self.calls.append(method)
        status = self.statuses[method]
        if status is None:
            raise OSError("connection reset")
        if status != 200:
            raise HTTPError(request.full_url, status, "refused", Message(), None)
        return _Response(b"" if method == "HEAD" else _page())


def _probe(tmp_path: Path, opener: _Opener) -> tuple[dict[str, Any], int]:
    with pytest.MonkeyPatch.context() as patch:
        DoorSeam(patch).opener(opener)
        report, code = run_source_candidate_probe(
            [URL], ledger_path=tmp_path / "ledger.json", feasibility_dir=tmp_path / "drafts"
        )
    result: dict[str, Any] = report["candidates"][0]
    return result, code


@pytest.mark.parametrize("head", [403, 405])
def test_a_refused_head_is_judged_by_its_one_get(tmp_path: Path, head: int) -> None:
    opener = _Opener(head=head, get=200)

    result, code = _probe(tmp_path, opener)

    assert code == 0
    assert result["outcome"] == "accept"
    assert opener.calls == ["HEAD", "GET"]
    assert result["http_evidence"]["head"]["status"] == head
    assert result["http_evidence"]["get"]["status"] == 200
    assert "client_refusal" not in result
    assert read_source_candidate_ledger(tmp_path / "ledger.json")[URL]["http_evidence"]["head"]["status"] == head


def test_a_get_refused_after_a_refused_head_keeps_the_first_request_diagnostics(tmp_path: Path) -> None:
    opener = _Opener(head=403, get=403)

    result, code = _probe(tmp_path, opener)

    assert code == 1
    assert result["outcome"] == "reject"
    assert opener.calls == ["HEAD", "GET"]
    refusal = result["client_refusal"]
    assert refusal[CLIENT_TLS_FIELD] == client_tls()
    assert refusal[FIRST_REQUEST_FIELD] is True
    assert refusal["hint"] == FIRST_REQUEST_REFUSAL_HINT


@pytest.mark.parametrize(("get", "answer"), [(500, "returned HTTP 500"), (None, "got no HTTP status")])
def test_a_refusal_of_the_head_alone_names_the_get_not_the_tls_stack(
    tmp_path: Path, get: int | None, answer: str
) -> None:
    opener = _Opener(head=403, get=get)

    result, code = _probe(tmp_path, opener)

    assert code == 1
    assert result["outcome"] == "reject"
    assert opener.calls == ["HEAD", "GET"]
    refusal = result["client_refusal"]
    assert refusal[FIRST_REQUEST_FIELD] is True
    assert refusal["hint"] == f"only the HEAD was refused (HTTP 403); the GET was tried and {answer}"
    assert refusal["hint"] != FIRST_REQUEST_REFUSAL_HINT


class _HeadRefusedRedirectingHandler(BaseHTTPRequestHandler):
    """Refuses HEAD with its planned status; answers GET with a redirect to the same path plus a slash."""

    head_status: ClassVar[int] = 403
    requests: ClassVar[list[tuple[str, str]]] = []

    def do_HEAD(self) -> None:
        self.requests.append(("HEAD", self.path))
        self.send_response(self.head_status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.requests.append(("GET", self.path))
        if not self.path.endswith("/"):
            self.send_response(302)
            self.send_header("Location", f"{self.path}/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = _page()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.mark.parametrize("head", [403, 405, 501])
def test_the_fallback_get_answering_a_redirect_is_judged_by_it_never_followed(tmp_path: Path, head: int) -> None:
    _HeadRefusedRedirectingHandler.head_status = head
    _HeadRefusedRedirectingHandler.requests = []
    server = HTTPServer(("127.0.0.1", 0), _HeadRefusedRedirectingHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/best-books"
        # No opener: the probe's own real transport, as a live probe uses.
        report, code = run_source_candidate_probe(
            [url], ledger_path=tmp_path / "ledger.json", feasibility_dir=tmp_path / "drafts"
        )
    finally:
        server.shutdown()
        server.server_close()

    result = report["candidates"][0]
    # One HEAD, one GET; the redirect to the slashed path is neither followed nor accepted.
    assert _HeadRefusedRedirectingHandler.requests == [("HEAD", "/best-books"), ("GET", "/best-books")]
    assert code == 1
    assert result["outcome"] == "reject"
    assert result["http_evidence"]["head"]["status"] == head
    assert result["http_evidence"]["get"]["status"] == 302


class _RedirectedHeadHandler(BaseHTTPRequestHandler):
    """Redirects HEAD of the candidate URL to a target that refuses HEAD with 403."""

    requests: ClassVar[list[tuple[str, str]]] = []

    def do_HEAD(self) -> None:
        self.requests.append(("HEAD", self.path))
        if self.path == "/best-books":
            self.send_response(301)
            self.send_header("Location", "/moved/best-books")
        else:
            self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.requests.append(("GET", self.path))
        body = _page()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


def test_a_redirected_head_is_reported_with_its_target_never_followed(tmp_path: Path) -> None:
    _RedirectedHeadHandler.requests = []
    server = HTTPServer(("127.0.0.1", 0), _RedirectedHeadHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        report, code = run_source_candidate_probe(
            [f"{base}/best-books"], ledger_path=tmp_path / "ledger.json", feasibility_dir=tmp_path / "drafts"
        )
    finally:
        server.shutdown()
        server.server_close()

    result = report["candidates"][0]
    # One HEAD; the redirect target's 403 is never asked for, and no fallback GET is sent.
    assert _RedirectedHeadHandler.requests == [("HEAD", "/best-books")]
    assert code == 1
    assert (result["outcome"], result["reason_code"]) == ("reject", "head_redirect")
    assert result["reason"] == f"HEAD answered a redirect (HTTP 301) to {base}/moved/best-books; probe that URL instead"
    assert result["http_evidence"]["head"]["status"] == 301
    assert "client_refusal" not in result


class _HeadLocationHandler(BaseHTTPRequestHandler):
    """Answers HEAD with a planned status and Location; GET with the page."""

    head_status: ClassVar[int] = 301
    location: ClassVar[str] = ""
    requests: ClassVar[list[tuple[str, str]]] = []

    def do_HEAD(self) -> None:
        self.requests.append(("HEAD", self.path))
        self.send_response(self.head_status)
        self.send_header("Location", self.location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.requests.append(("GET", self.path))
        body = _page()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


def _probe_head_location(tmp_path: Path, status: int, location: str) -> tuple[dict[str, Any], str]:
    _HeadLocationHandler.head_status = status
    _HeadLocationHandler.location = location
    _HeadLocationHandler.requests = []
    server = HTTPServer(("127.0.0.1", 0), _HeadLocationHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        report, _code = run_source_candidate_probe(
            [f"{base}/best-books"], ledger_path=tmp_path / "ledger.json", feasibility_dir=tmp_path / "drafts"
        )
    finally:
        server.shutdown()
        server.server_close()
    return report["candidates"][0], base


def test_a_redirect_target_is_named_without_its_credentials_query_or_fragment(tmp_path: Path) -> None:
    result, base = _probe_head_location(
        tmp_path, 302, "https://agent:hunter2@127.0.0.1:8443/moved/best-books?token=SECRET123#private"
    )

    assert result["reason"] == (
        "HEAD answered a redirect (HTTP 302) to https://127.0.0.1:8443/moved/best-books; probe that URL instead"
    )
    written = "".join(path.read_text(encoding="utf-8") for path in tmp_path.rglob("*") if path.is_file())
    assert "moved/best-books" in written
    for secret in ("agent", "hunter2", "SECRET123", "token=", "private"):
        assert secret not in json.dumps(result), secret
        assert secret not in written, secret


def test_a_malformed_location_on_a_refused_head_keeps_its_status_and_the_get(tmp_path: Path) -> None:
    result, _base = _probe_head_location(tmp_path, 403, "http://[not-a-host/x")

    assert _HeadLocationHandler.requests == [("HEAD", "/best-books"), ("GET", "/best-books")]
    assert result["outcome"] == "accept"
    assert result["http_evidence"]["head"]["status"] == 403


class _GetRedirectHandler(BaseHTTPRequestHandler):
    """Answers HEAD with 200; GET with a redirect to the same path plus a slash, whose target serves the page."""

    requests: ClassVar[list[tuple[str, str]]] = []

    def do_HEAD(self) -> None:
        self.requests.append(("HEAD", self.path))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        self.requests.append(("GET", self.path))
        if not self.path.endswith("/"):
            self.send_response(302)
            self.send_header("Location", f"{self.path}/?session=SECRET456")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = _page()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


def test_a_get_after_a_head_answered_200_follows_no_redirect(tmp_path: Path) -> None:
    _GetRedirectHandler.requests = []
    server = HTTPServer(("127.0.0.1", 0), _GetRedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        report, code = run_source_candidate_probe(
            [f"{base}/best-books"], ledger_path=tmp_path / "ledger.json", feasibility_dir=tmp_path / "drafts"
        )
    finally:
        server.shutdown()
        server.server_close()

    result = report["candidates"][0]
    # One HEAD, one GET: the redirect to the slashed path is named, never followed nor accepted.
    assert _GetRedirectHandler.requests == [("HEAD", "/best-books"), ("GET", "/best-books")]
    assert code == 1
    assert (result["outcome"], result["reason_code"]) == ("reject", "get_redirect")
    assert result["reason"] == f"GET answered a redirect (HTTP 302) to {base}/best-books/; probe that URL instead"
    assert result["http_evidence"]["get"]["status"] == 302
    assert "SECRET456" not in json.dumps(result)

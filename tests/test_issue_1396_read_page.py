"""``./scripts/read-page``: one page read through the Web Door (#1396).

Every test replaces the door's one seam, ``web_door.transport``; nothing
reaches a real host. The door's clocks are one fake clock that the command's
wait moves, so a pause is observed, not slept.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any
from urllib.request import Request

import pytest
from door_fakes import DoorTransport
from door_fakes import Redirect

from autoscout import cross_process_pacing
from autoscout import host_pacing
from autoscout import read_page
from autoscout import web_door
from autoscout.host_policy import HostPolicyError
from autoscout.host_policy import committed_policy
from autoscout.read_page import EXIT_ANSWERED
from autoscout.read_page import EXIT_HTTP_ERROR
from autoscout.read_page import EXIT_NO_ANSWER
from autoscout.read_page import EXIT_REFUSED
from autoscout.read_page import EXIT_USAGE
from autoscout.read_page import UNKNOWN_HOST_PAUSE_SECONDS
from autoscout.source_collectors.base import COLLECTOR_USER_AGENT

REPO_ROOT = Path(__file__).resolve().parents[1]
KIRKUS = "https://www.kirkusreviews.com/book-reviews/a/b/"
AMAZON = "https://www.amazon.com/dp/0000000001"


class _Clock:
    """One clock for host pacing, the wall clock across processes and the handoff; the command's sleep moves it."""

    def __init__(self) -> None:
        self.now = 2_000_000_000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    for name in ("clock", "handoff_clock"):
        monkeypatch.setattr(cross_process_pacing, name, fake)
    monkeypatch.setattr(host_pacing, "clock", fake)
    return fake


class _Recording(DoorTransport):
    """A door transport that also keeps each request's headers and method."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.sent: list[Request] = []

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        self.sent.append(request)
        return super().__call__(request, timeout, handlers)


def _unreachable(request: Request, timeout: float, handlers: Any = ()) -> Any:
    raise AssertionError(f"a request reached the transport: {request.full_url}")


def _run(clock: _Clock, *argv: str) -> tuple[int, bytes, dict[str, Any]]:
    stdout, stderr = io.BytesIO(), io.StringIO()
    code = read_page.main(list(argv), stdout=stdout, stderr=stderr, sleep=clock.sleep)
    lines = stderr.getvalue().splitlines()
    report = json.loads(lines[-1]) if lines and lines[-1].startswith("{") else {}
    return code, stdout.getvalue(), report


def test_a_page_is_read_once_with_the_collector_user_agent(door_seam, clock: _Clock) -> None:
    transport = door_seam.transport(_Recording({KIRKUS: "<html>review</html>"}))
    code, body, report = _run(clock, KIRKUS)
    assert code == EXIT_ANSWERED
    assert body == b"<html>review</html>"
    assert report == {
        "status": 200,
        "final_url": KIRKUS,
        "content_type": "text/html; charset=utf-8",
        "bytes": len(body),
        "truncated": False,
    }
    assert [request.full_url for request in transport.sent] == [KIRKUS]
    assert transport.sent[0].get_method() == "GET"
    assert transport.sent[0].get_header("User-agent") == COLLECTOR_USER_AGENT


def test_two_reads_of_one_entry_in_a_row_wait_the_entrys_pause(door_seam, clock: _Clock) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "page"}))
    entry = committed_policy().entry_for_url(KIRKUS)
    assert entry is not None and entry.min_delay_seconds > 0
    assert _run(clock, KIRKUS)[0] == EXIT_ANSWERED
    assert clock.sleeps == []
    assert _run(clock, KIRKUS)[0] == EXIT_ANSWERED
    assert sum(clock.sleeps) == pytest.approx(entry.min_delay_seconds)


def test_a_host_without_an_entry_is_read_after_the_default_pause(door_seam, clock: _Clock) -> None:
    url = "https://books.example/list"
    assert committed_policy().entry_for_url(url) is None
    door_seam.transport(DoorTransport({url: "page"}))
    assert _run(clock, url)[0] == EXIT_ANSWERED
    assert clock.sleeps == [UNKNOWN_HOST_PAUSE_SECONDS]


def test_a_refused_host_is_refused_before_any_connection(door_seam, clock: _Clock) -> None:
    door_seam.transport(_unreachable)
    entry = committed_policy().entry_for_host("www.npr.org")
    assert entry is not None and entry.refused
    code, body, report = _run(clock, "https://www.npr.org/books")
    assert code == EXIT_REFUSED
    assert body == b""
    assert report["refused"] == "host_refused"
    assert report["entry"] == entry.id
    assert entry.basis in report["message"]
    assert report["next"]
    assert clock.sleeps == []


def test_a_path_outside_the_entrys_paths_is_refused(door_seam, clock: _Clock) -> None:
    door_seam.transport(_unreachable)
    code, _, report = _run(clock, "https://www.todostuslibros.com/autores/x")
    assert code == EXIT_REFUSED
    assert (report["refused"], report["entry"]) == ("path_not_allowed", "todostuslibros")


def test_a_run_server_only_entry_is_refused_on_a_development_checkout(
    door_seam, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, cross_process_pacing.DEVELOPMENT)
    door_seam.transport(_unreachable)
    code, _, report = _run(clock, AMAZON)
    assert code == EXIT_REFUSED
    assert (report["refused"], report["entry"]) == ("run_server_only", "amazon")
    assert "run server" in report["next"]


def test_the_cap_refuses_the_request_past_it(door_seam, clock: _Clock) -> None:
    entry = committed_policy().entry_for_url(AMAZON)
    assert entry is not None and entry.cap is not None
    transport = door_seam.transport(DoorTransport({AMAZON: "page"}))
    for _ in range(entry.cap.requests):
        assert _run(clock, AMAZON)[0] == EXIT_ANSWERED
    code, _, report = _run(clock, AMAZON)
    assert code == EXIT_REFUSED
    assert (report["refused"], report["entry"]) == ("cap_used_up", "amazon")
    assert len(transport.requests) == entry.cap.requests


def test_a_wait_longer_than_max_wait_sends_nothing(door_seam, clock: _Clock) -> None:
    transport = door_seam.transport(DoorTransport({AMAZON: "page"}))
    assert _run(clock, AMAZON)[0] == EXIT_ANSWERED
    code, _, report = _run(clock, AMAZON, "--max-wait", "30")
    assert code == EXIT_NO_ANSWER
    assert "--max-wait" in report["error"]
    assert len(transport.requests) == 1


def test_an_http_error_is_its_own_exit_with_no_body(door_seam, clock: _Clock) -> None:
    door_seam.transport(DoorTransport({}, default=None))
    code, body, report = _run(clock, KIRKUS)
    assert code == EXIT_HTTP_ERROR
    assert body == b""
    assert (report["status"], report["final_url"]) == (404, KIRKUS)


def test_the_body_is_cut_at_max_bytes(door_seam, clock: _Clock) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "x" * 100}))
    code, body, report = _run(clock, KIRKUS, "--max-bytes", "10")
    assert code == EXIT_ANSWERED
    assert body == b"x" * 10
    assert (report["bytes"], report["truncated"]) == (10, True)


class _EndlessBody:
    """A response whose body never ends: only a read with a size returns."""

    status = 200

    def __init__(self, url: str) -> None:
        self.url = url
        self.headers = {"Content-Type": "application/octet-stream"}

    def geturl(self) -> str:
        return self.url

    def read(self, amount: int | None = None) -> bytes:
        assert amount is not None, "the body was read without a bound"
        return b"y" * amount

    def close(self) -> None:
        return None

    def __enter__(self) -> _EndlessBody:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_the_body_is_never_read_past_the_cap(door_seam, clock: _Clock) -> None:
    door_seam.transport(lambda request, timeout, handlers=(): _EndlessBody(request.full_url))
    code, body, report = _run(clock, KIRKUS, "--max-bytes", "5")
    assert code == EXIT_ANSWERED
    assert body == b"y" * 5
    assert report["truncated"] is True


def test_a_redirect_inside_the_entry_is_followed_after_its_pause(door_seam, clock: _Clock) -> None:
    moved = "https://www.kirkusreviews.com/book-reviews/a/c/"
    transport = door_seam.transport(DoorTransport({KIRKUS: Redirect(moved), moved: "moved page"}))
    entry = committed_policy().entry_for_url(KIRKUS)
    assert entry is not None
    code, body, report = _run(clock, KIRKUS)
    assert code == EXIT_ANSWERED
    assert body == b"moved page"
    assert report["final_url"] == moved
    assert transport.requests == [KIRKUS, moved]
    assert sum(clock.sleeps) == pytest.approx(entry.min_delay_seconds)


def test_a_redirect_into_another_entry_is_refused_after_the_first_request(door_seam, clock: _Clock) -> None:
    other = "https://apps.npr.org/best-books/"
    transport = door_seam.transport(DoorTransport({KIRKUS: Redirect(other), other: "other"}))
    code, body, report = _run(clock, KIRKUS)
    assert code == EXIT_REFUSED
    assert body == b""
    assert report["refused"] == "redirect_into_another_entry"
    assert transport.requests == [KIRKUS]


def test_the_body_goes_to_out_and_nothing_else_is_written(
    door_seam, clock: _Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "page"}))
    monkeypatch.chdir(tmp_path)
    before = _repository_changes()
    code, body, report = _run(clock, KIRKUS, "--out", "page.html")
    assert code == EXIT_ANSWERED
    assert body == b""
    assert report["out"] == "page.html"
    assert [path.name for path in tmp_path.iterdir()] == ["page.html"]
    assert (tmp_path / "page.html").read_bytes() == b"page"
    assert _repository_changes() == before


def _repository_changes() -> str:
    return subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--ignored", "--", "data", "runs"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


@pytest.mark.parametrize(
    "argv",
    [[], [KIRKUS, "--max-bytes", "0"], [KIRKUS, "--timeout", "0"], [KIRKUS, "--max-wait", "-1"], [KIRKUS, "--x"]],
)
def test_a_usage_error_sends_nothing(door_seam, clock: _Clock, argv: list[str]) -> None:
    door_seam.transport(_unreachable)
    assert _run(clock, *argv)[0] == EXIT_USAGE


def test_a_url_the_door_cannot_read_is_refused(door_seam, clock: _Clock) -> None:
    door_seam.transport(_unreachable)
    code, _, report = _run(clock, "ftp://books.example/file")
    assert code == EXIT_REFUSED
    assert (report["refused"], report["entry"]) == ("scheme_not_allowed", None)


def test_the_launcher_runs_from_any_directory(tmp_path: Path) -> None:
    """Through the launcher, a URL the door refuses by its scheme: nothing is sent."""
    result = subprocess.run(
        [str(REPO_ROOT / "scripts" / "read-page"), "ftp://books.example/file"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == EXIT_REFUSED, result.stderr
    assert json.loads(result.stderr.splitlines()[-1])["refused"] == "scheme_not_allowed"
    assert result.stdout == ""


class _Failing(DoorTransport):
    """A door transport that records each request and raises *error* for it."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error = error

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        self.requests.append(request.full_url)
        self.timeouts.append(timeout)
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
        TimeoutError("timed out"),
        ConnectionResetError(104, "Connection reset by peer"),
        http.client.BadStatusLine("HTTP/9 x"),
        http.client.LineTooLong("header line"),
        http.client.RemoteDisconnected("Remote end closed connection without response"),
    ],
    ids=["refused", "timeout", "reset", "bad-status-line", "line-too-long", "remote-disconnected"],
)
def test_no_answer_is_exit_4_after_one_request_and_no_traceback(door_seam, clock: _Clock, error: BaseException) -> None:
    transport = door_seam.transport(_Failing(error))
    code, body, report = _run(clock, KIRKUS)
    assert code == EXIT_NO_ANSWER
    assert body == b""
    assert report["error"].startswith("no answer: ")
    assert transport.requests == [KIRKUS]


def test_an_http_error_is_not_asked_again(door_seam, clock: _Clock) -> None:
    transport = door_seam.transport(DoorTransport({}, default=None))
    assert _run(clock, KIRKUS)[0] == EXIT_HTTP_ERROR
    assert transport.requests == [KIRKUS]


class _CutBody(_EndlessBody):
    """A response whose body breaks off while it is read."""

    def __init__(self, url: str, error: BaseException) -> None:
        super().__init__(url)
        self.error = error

    def read(self, amount: int | None = None) -> bytes:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), http.client.IncompleteRead(b"part", 10), ConnectionResetError(104, "reset")],
    ids=["timeout", "incomplete-read", "reset"],
)
def test_a_body_cut_off_while_read_is_exit_4(door_seam, clock: _Clock, error: BaseException) -> None:
    door_seam.transport(lambda request, timeout, handlers=(): _CutBody(request.full_url, error))
    code, body, report = _run(clock, KIRKUS)
    assert code == EXIT_NO_ANSWER
    assert body == b""
    assert report["error"].startswith("the answer was cut off: ")


def test_an_invalid_url_raised_by_the_connection_is_refused(door_seam, clock: _Clock) -> None:
    door_seam.transport(_Failing(http.client.InvalidURL("nonnumeric port: 'x'")))
    code, _, report = _run(clock, KIRKUS)
    assert code == EXIT_REFUSED
    assert report["refused"] == "url_unreadable"


@pytest.mark.parametrize(
    "url",
    [
        "www.kirkusreviews.com/book-reviews/a/b/",
        "https://[::1/x",
        "https://books.example/a b",
        "https://books.example/\x07",
    ],
    ids=["no-scheme", "broken-ipv6", "space", "control-character"],
)
def test_a_url_that_cannot_be_sent_is_refused_before_any_connection(door_seam, clock: _Clock, url: str) -> None:
    door_seam.transport(_unreachable)
    code, body, report = _run(clock, url)
    assert code == EXIT_REFUSED
    assert body == b""
    assert (report["refused"], report["entry"]) == ("url_unreadable", None)
    assert "https://" in report["next"]
    assert clock.sleeps == []


def test_the_timeout_reaches_the_door(door_seam, clock: _Clock) -> None:
    transport = door_seam.transport(DoorTransport({KIRKUS: "page"}))
    assert _run(clock, KIRKUS, "--timeout", "7.5")[0] == EXIT_ANSWERED
    assert transport.timeouts == [7.5]


def test_a_host_policy_that_cannot_be_loaded_sends_nothing_and_is_exit_4(
    door_seam, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    door_seam.transport(_unreachable)

    def broken() -> Any:
        raise HostPolicyError("host-policy.json: not JSON")

    monkeypatch.setattr(web_door, "committed_door", broken)
    stdout, stderr = io.BytesIO(), io.StringIO()
    code = read_page.main([KIRKUS], stdout=stdout, stderr=stderr, sleep=clock.sleep)
    assert code == EXIT_NO_ANSWER
    assert "Host Policy cannot be loaded" in stderr.getvalue()
    assert stdout.getvalue() == b""


def test_a_body_of_exactly_max_bytes_is_whole(door_seam, clock: _Clock) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "x" * 10}))
    code, body, report = _run(clock, KIRKUS, "--max-bytes", "10")
    assert code == EXIT_ANSWERED
    assert body == b"x" * 10
    assert (report["bytes"], report["truncated"]) == (10, False)


def test_max_wait_bounds_the_waits_in_all_not_each_wait(door_seam, clock: _Clock) -> None:
    """The second read waits the entry's pause before its request and again before its redirect hop."""
    moved = "https://www.kirkusreviews.com/book-reviews/a/c/"
    transport = door_seam.transport(DoorTransport({KIRKUS: Redirect(moved), moved: "moved page"}))
    entry = committed_policy().entry_for_url(KIRKUS)
    assert entry is not None
    assert _run(clock, KIRKUS)[0] == EXIT_ANSWERED
    clock.sleeps.clear()
    code, _, report = _run(clock, KIRKUS, "--max-wait", str(entry.min_delay_seconds * 1.5))
    assert code == EXIT_NO_ANSWER
    assert "nothing more was sent" in report["error"]
    assert transport.requests == [KIRKUS, moved, KIRKUS]
    assert sum(clock.sleeps) <= entry.min_delay_seconds * 1.5


def test_max_wait_zero_names_the_commands_own_pause_for_a_host_without_an_entry(door_seam, clock: _Clock) -> None:
    door_seam.transport(_unreachable)
    code, _, report = _run(clock, "https://books.example/list", "--max-wait", "0")
    assert code == EXIT_NO_ANSWER
    assert "the command's own" in report["error"]
    assert "Web Door" not in report["error"]


def test_a_redirect_into_another_entry_names_the_host_it_went_to(door_seam, clock: _Clock) -> None:
    other = "https://apps.npr.org/best-books/"
    door_seam.transport(DoorTransport({KIRKUS: Redirect(other)}))
    _, _, report = _run(clock, KIRKUS)
    assert report["redirect_host"] == "apps.npr.org"
    assert "redirect_host" in report["next"]


@pytest.mark.parametrize("out", ["missing/page.html", "."], ids=["missing-parent", "directory"])
def test_an_out_that_cannot_be_written_is_refused_before_sending(
    door_seam, clock: _Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, out: str
) -> None:
    door_seam.transport(_unreachable)
    monkeypatch.chdir(tmp_path)
    stdout, stderr = io.BytesIO(), io.StringIO()
    code = read_page.main([KIRKUS, "--out", out], stdout=stdout, stderr=stderr, sleep=clock.sleep)
    assert code == EXIT_USAGE
    assert "nothing was sent" in stderr.getvalue()
    assert list(tmp_path.iterdir()) == []


def test_an_existing_out_file_is_replaced(door_seam, clock: _Clock, tmp_path: Path) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "new"}))
    out = tmp_path / "page.html"
    out.write_bytes(b"old and longer")
    assert _run(clock, KIRKUS, "--out", str(out))[0] == EXIT_ANSWERED
    assert out.read_bytes() == b"new"


class _ClosedPipe(io.BytesIO):
    def write(self, data: Any) -> int:
        raise BrokenPipeError(32, "Broken pipe")


def test_a_closed_stdout_keeps_the_report_and_ends_cleanly(door_seam, clock: _Clock) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "page"}))
    stderr = io.StringIO()
    code = read_page.main([KIRKUS], stdout=_ClosedPipe(), stderr=stderr, sleep=clock.sleep)
    assert code == EXIT_ANSWERED
    assert json.loads(stderr.getvalue().splitlines()[-1])["status"] == 200


_CLOSED_PIPE_SCRIPT = """
import sys
from autoscout import read_page, web_door
sys.path.insert(0, sys.argv[1])
from door_fakes import DoorTransport
web_door.transport = DoorTransport({"https://books.example/": "x" * 100})
raise SystemExit(read_page.main(["https://books.example/list"], sleep=lambda seconds: None))
"""


def test_a_reader_that_closes_the_pipe_early_gets_no_traceback(tmp_path: Path) -> None:
    """As ``./scripts/read-page <url> | head -c 0``: stdout is a pipe whose reader is gone."""
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:
        result = subprocess.run(
            [sys.executable, "-c", _CLOSED_PIPE_SCRIPT, str(REPO_ROOT / "tests")],
            stdout=write_end,
            stderr=subprocess.PIPE,
            cwd=REPO_ROOT,
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT), cross_process_pacing.WEB_DOOR_DIR_ENV: str(tmp_path)},
            text=True,
            check=False,
            timeout=60,
        )
    finally:
        os.close(write_end)
    assert result.returncode == EXIT_ANSWERED, result.stderr
    assert len(result.stderr.splitlines()) == 1, result.stderr
    assert json.loads(result.stderr.splitlines()[-1])["status"] == 200


def test_a_url_outside_ascii_is_refused_before_the_door_admits_it(door_seam, clock: _Clock) -> None:
    """The HTTP client cannot send it; the door is not asked, so the entry's next read does not wait."""
    transport = door_seam.transport(DoorTransport({"https://www.kirkusreviews.com/": "page"}))
    code, body, report = _run(clock, "https://www.kirkusreviews.com/search/?q=Брегман")
    assert code == EXIT_REFUSED
    assert body == b""
    assert (report["refused"], report["entry"]) == ("url_unreadable", None)
    assert "Percent-encode" in report["next"]
    assert transport.requests == []
    assert _run(clock, KIRKUS)[0] == EXIT_ANSWERED
    assert clock.sleeps == []


@pytest.mark.parametrize("option", ["--timeout", "--max-wait"])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_a_number_that_is_not_finite_is_a_usage_error(door_seam, clock: _Clock, option: str, value: str) -> None:
    door_seam.transport(_unreachable)
    assert _run(clock, KIRKUS, option, value)[0] == EXIT_USAGE


class _Interleaved:
    """stdout and stderr writing into one list, to see which came first."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []
        outer = self

        class Out(io.BytesIO):
            def write(self, data: Any) -> int:
                outer.events.append(("stdout", bytes(data).decode()))
                return len(data)

        class Err(io.StringIO):
            def write(self, text: str) -> int:
                outer.events.append(("stderr", text))
                return len(text)

        self.stdout = Out()
        self.stderr = Err()


def test_the_report_line_comes_before_the_body(door_seam, clock: _Clock) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "page"}))
    streams = _Interleaved()
    assert read_page.main([KIRKUS], stdout=streams.stdout, stderr=streams.stderr, sleep=clock.sleep) == 0
    written = [(stream, text) for stream, text in streams.events if text.strip()]
    assert written[0][0] == "stderr" and written[0][1].startswith("{")
    assert written[-1] == ("stdout", "page")


@pytest.mark.parametrize(
    ("transport", "expected"),
    [
        (_unreachable, None),
        (DoorTransport({}, default=None), EXIT_HTTP_ERROR),
        (_Failing(TimeoutError("timed out")), EXIT_NO_ANSWER),
        (lambda request, timeout, handlers=(): _CutBody(request.full_url, TimeoutError("timed out")), EXIT_NO_ANSWER),
    ],
    ids=["refused", "http-error", "no-answer", "cut-off"],
)
def test_an_existing_out_is_kept_and_none_is_made_unless_answered(
    door_seam, clock: _Clock, tmp_path: Path, transport: Any, expected: int | None
) -> None:
    if expected is None:  # a refusal: a host that refuses AutoScout
        door_seam.transport(_unreachable)
        url = "https://www.npr.org/books"
        expected = EXIT_REFUSED
    else:
        door_seam.transport(transport)
        url = KIRKUS
    kept, missing = tmp_path / "kept.html", tmp_path / "new.html"
    kept.write_bytes(b"old")
    for out in (kept, missing):
        assert _run(clock, url, "--out", str(out))[0] == expected
    assert kept.read_bytes() == b"old"
    assert not missing.exists()


def test_a_read_only_out_is_refused_before_sending(door_seam, clock: _Clock, tmp_path: Path) -> None:
    door_seam.transport(_unreachable)
    out = tmp_path / "page.html"
    out.write_bytes(b"old")
    out.chmod(0o444)
    stderr = io.StringIO()
    code = read_page.main([KIRKUS, "--out", str(out)], stdout=io.BytesIO(), stderr=stderr, sleep=clock.sleep)
    assert code == EXIT_USAGE
    assert "nothing was sent" in stderr.getvalue()
    assert out.read_bytes() == b"old"


def test_an_out_that_fails_while_written_is_not_exit_0(
    door_seam, clock: _Clock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "page"}))

    def full(self: Path, data: bytes) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "write_bytes", full)
    code, _, report = _run(clock, KIRKUS, "--out", str(tmp_path / "page.html"))
    assert code == EXIT_NO_ANSWER
    assert "could not be written" in report["error"]


class _FullDevice(io.BytesIO):
    def write(self, data: Any) -> int:
        raise OSError(28, "No space left on device")


def test_stdout_on_a_full_device_keeps_the_report_and_is_not_exit_0(door_seam, clock: _Clock) -> None:
    door_seam.transport(DoorTransport({KIRKUS: "page"}))
    stderr = io.StringIO()
    code = read_page.main([KIRKUS], stdout=_FullDevice(), stderr=stderr, sleep=clock.sleep)
    assert code == EXIT_NO_ANSWER
    lines = stderr.getvalue().splitlines()
    assert json.loads(lines[0])["status"] == 200
    assert "could not be written to stdout" in lines[1]


_CLOSED_STDOUT_SCRIPT = """
import sys
from autoscout import read_page, web_door
sys.path.insert(0, sys.argv[1])
from door_fakes import DoorTransport
web_door.transport = DoorTransport({"https://books.example/": "page"})
raise SystemExit(read_page.main(["https://books.example/list"], sleep=lambda seconds: None))
"""


def test_a_closed_stdout_ends_cleanly_with_the_report(tmp_path: Path) -> None:
    """As ``./scripts/read-page <url> >&-``: Python starts with no stdout at all."""
    result = subprocess.run(
        ["bash", "-c", 'exec "$0" -c "$1" "$2" >&-', sys.executable, _CLOSED_STDOUT_SCRIPT, str(REPO_ROOT / "tests")],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT), cross_process_pacing.WEB_DOOR_DIR_ENV: str(tmp_path)},
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == EXIT_ANSWERED, result.stderr
    assert len(result.stderr.splitlines()) == 1, result.stderr
    assert json.loads(result.stderr)["status"] == 200

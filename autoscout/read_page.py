"""Read one page through the Web Door: what an agent runs instead of ``curl`` (#1396).

``./scripts/read-page <url> [--out <file>]`` sends one GET through the Web
Door (``web_door.send``), so the Host Policy applies as for any collector: a
refused host or path is refused before any connection, the entry's pause and
cap are kept across processes, and an entry read only by the run server is
refused on any other machine. Redirects are followed as the door follows
them, every hop checked; a hop into another Host Policy entry is refused.

It is not a crawler: one URL per invocation, no retry. It is read-only: it
writes no state, no ledger and no Candidate History; only the ``--out`` file
when one is given (replaced when it exists, as ``curl -o`` does). The Web
Door's own files (``AUTOSCOUT_WEB_DOOR_DIR``) keep the entry's pause and cap,
as for every request.

Output. One JSON line on stderr says what happened, printed before the body
so a reader that closes stdout early (``| head``) still gets it: ``status``,
``final_url``, ``content_type``, ``bytes`` and ``truncated`` for an answer,
the error status for an HTTP error, and ``refused`` (the door's reason code),
``entry``, ``message`` and ``next`` for a refusal. The body goes to stdout,
or to ``--out``. Exit codes: :data:`EXIT_ANSWERED`, :data:`EXIT_HTTP_ERROR`,
:data:`EXIT_USAGE`, :data:`EXIT_REFUSED`, :data:`EXIT_NO_ANSWER`.
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import sys
import urllib.error
from collections.abc import Callable
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from typing import BinaryIO
from typing import TextIO
from urllib.request import Request

from autoscout import elapsed_time
from autoscout import web_door
from autoscout.host_policy import HostPolicyError
from autoscout.host_policy import url_host
from autoscout.source_collectors.base import COLLECTOR_USER_AGENT

EXIT_ANSWERED = 0
EXIT_HTTP_ERROR = 1
EXIT_USAGE = 2
EXIT_REFUSED = 3
EXIT_NO_ANSWER = 4

DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_BYTES = 2_000_000
# The longest the command waits in all (its own pause, the entry's pause, another process holding it) before giving up.
DEFAULT_MAX_WAIT_SECONDS = 120.0
# A host without a Host Policy entry: the door keeps no pause across processes for it, so the command
# waits this long before its request, as the description enrichment keeps one second between two requests to
# a host (``MIN_HOST_INTERVAL_SECONDS``). Two reads in a row then reach such a host at least a second apart.
UNKNOWN_HOST_PAUSE_SECONDS = 1.0

# The reason code of a URL the command cannot send (no scheme, a broken host, a space), as the door names it.
_URL_UNREADABLE = web_door.REASON_URL_UNREADABLE

# What to do next after each refusal, in one line.
_NEXT: dict[str, str] = {
    web_door.REASON_HOST_REFUSED: "This host refuses AutoScout: do not fetch it in any other way.",
    web_door.REASON_PATH_NOT_ALLOWED: (
        "The entry allows only some paths on this host: read one of those, and do not fetch this path another way."
    ),
    web_door.REASON_RUN_SERVER_ONLY: "Only the run server reads this entry: run the command on the run server.",
    web_door.REASON_CAP_USED_UP: (
        "The entry's cap is used up: wait for its window to pass, and do not fetch the host another way."
    ),
    web_door.REASON_STATE_UNAVAILABLE: (
        "The Web Door's files cannot be written here, so a capped entry is refused: run it where they can be."
    ),
    web_door.REASON_REDIRECT_INTO_ANOTHER_ENTRY: (
        "The page redirected to redirect_host, in another Host Policy entry, which the door does not follow "
        "within one request: if that entry allows it, read the page on that host with its own command."
    ),
    web_door.REASON_REDIRECT_TO_LOOPBACK: "The page redirected to this machine: do not follow it.",
    web_door.REASON_SCHEME_NOT_ALLOWED: "Give an http or https URL.",
    _URL_UNREADABLE: "Give a full http or https URL (https://host/path) with a plain host and no spaces.",
}
# The next line for a URL with a character outside ASCII, which the HTTP client cannot send.
_NEXT_NON_ASCII = (
    "Percent-encode the characters outside ASCII (Брегман is %D0%91%D1%80%D0%B5%D0%B3%D0%BC%D0%B0%D0%BD; "
    "a host in another script is written in its xn-- form) and read the URL again."
)


class _WaitTooLong(urllib.error.URLError):
    """A wait would take the command past ``--max-wait``; nothing more was sent."""


class _Waits:
    """The command's waits, refusing one that would take them past *max_wait_seconds* in all."""

    def __init__(self, sleep: Callable[[float], None], max_wait_seconds: float) -> None:
        self._sleep = sleep
        self._max = max_wait_seconds
        self.waited = 0.0

    def own_pause(self, seconds: float) -> None:
        """The command's own pause before a host without a Host Policy entry."""
        self._wait(seconds, f"the command's own {seconds:g} s pause before a host without a Host Policy entry")

    def door(self, seconds: float) -> None:
        """A wait the Web Door asks for: the entry's pause, or another process holding the entry."""
        self._wait(seconds, "the Web Door's wait (the entry's pause, or another process holding the host)")

    def _wait(self, seconds: float, what: str) -> None:
        if self.waited + seconds > self._max:
            raise _WaitTooLong(
                f"{what} would take the waits to {self.waited + seconds:g} s in all, more than --max-wait {self._max:g} s"
            )
        self.waited += seconds
        self._sleep(seconds)


def read_page(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
    sleep: Callable[[float], None] = elapsed_time.sleep,
) -> tuple[int, dict[str, Any], bytes]:
    """Send one GET for *url* through the Web Door: the exit code, the report line and the body (at most *max_bytes*).

    Raises ``HostPolicyError`` when the Host Policy cannot be loaded.
    """
    waits = _Waits(sleep, max_wait_seconds)
    if any(character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F for character in url):
        return EXIT_REFUSED, _unreadable(url, "the URL holds a space or a control character"), b""
    if not url.isascii():
        report = _unreadable(url, "the URL holds characters outside ASCII, which the HTTP client cannot send")
        return EXIT_REFUSED, {**report, "next": _NEXT_NON_ASCII}, b""
    try:
        request = Request(url, headers={"User-Agent": COLLECTOR_USER_AGENT, "Accept": "*/*"}, method="GET")
    except ValueError as exc:
        return EXIT_REFUSED, _unreadable(url, str(exc)), b""
    try:
        if web_door.committed_door().policy.entry_for_url(url) is None and url_host(url):
            waits.own_pause(UNKNOWN_HOST_PAUSE_SECONDS)
        response = web_door.send(
            request, owner=object(), wait=waits.door, timeout=timeout, redirects=web_door.FOLLOW_REDIRECTS
        )
    except web_door.WebDoorRefusal as refusal:
        return EXIT_REFUSED, _refusal_report(refusal), b""
    except urllib.error.HTTPError as error:
        error.close()
        report = {"status": error.code, "final_url": error.geturl() or url, "error": str(error.reason)}
        return EXIT_HTTP_ERROR, report, b""
    except http.client.InvalidURL as exc:
        return EXIT_REFUSED, _unreadable(url, str(exc)), b""
    except _WaitTooLong as exc:
        return EXIT_NO_ANSWER, {"final_url": url, "error": f"{exc.reason}; nothing more was sent"}, b""
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        return EXIT_NO_ANSWER, {"final_url": url, "error": f"no answer: {_named(reason)}"}, b""
    with response:
        try:
            body = response.read(max_bytes + 1)
        except (OSError, http.client.HTTPException) as exc:
            return EXIT_NO_ANSWER, {"final_url": url, "error": f"the answer was cut off: {_named(exc)}"}, b""
        report = {
            "status": response.status,
            "final_url": response.geturl(),
            "content_type": response.headers.get("Content-Type"),
            "bytes": min(len(body), max_bytes),
            "truncated": len(body) > max_bytes,
        }
    return EXIT_ANSWERED, report, body[:max_bytes]


def _named(reason: object) -> str:
    text = str(reason)
    return f"{type(reason).__name__}: {text}" if isinstance(reason, BaseException) else text


def _unreadable(url: str, problem: str) -> dict[str, Any]:
    return {
        "refused": _URL_UNREADABLE,
        "entry": None,
        "message": f"the URL {url!r} cannot be sent: {problem}",
        "next": _NEXT[_URL_UNREADABLE],
    }


def _refusal_report(refusal: web_door.WebDoorRefusal) -> dict[str, Any]:
    report: dict[str, Any] = {
        "refused": refusal.reason_code,
        "entry": refusal.entry_id,
        "message": str(refusal.reason),
        "next": _NEXT.get(refusal.reason_code, "Do not fetch this URL in any other way."),
    }
    if refusal.reason_code == web_door.REASON_REDIRECT_INTO_ANOTHER_ENTRY:
        report["redirect_host"] = refusal.host
    return report


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="./scripts/read-page",
        description=(
            "Read one page through the Web Door (one GET, no retry). One JSON line on stderr reports the answer "
            "or the refusal; the body goes to stdout or --out (replaced when it exists)."
        ),
    )
    parser.add_argument("url", help="the http or https URL to read")
    parser.add_argument("--out", type=Path, help="write the body to this file instead of stdout")
    parser.add_argument("--timeout", type=_finite, default=DEFAULT_TIMEOUT_SECONDS, help="socket timeout, seconds")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="keep at most this many bytes")
    parser.add_argument(
        "--max-wait", type=_finite, default=DEFAULT_MAX_WAIT_SECONDS, help="give up when the waits would be longer"
    )
    return parser


def _finite(text: str) -> float:
    """A number of seconds: ``nan`` and ``inf`` are refused, since neither bounds anything."""
    value = float(text)
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError(f"{text!r} is not a finite number")
    return value


def _unwritable(out: Path) -> str | None:
    """Why the body could not be written to *out*, checked before anything is sent; ``None`` when it can."""
    if out.is_dir():
        return f"--out {out} is a directory"
    parent = out.parent if str(out.parent) else Path(".")
    if not parent.is_dir():
        return f"--out {out}: the directory {parent} does not exist"
    if out.exists() and not os.access(out, os.W_OK):
        return f"--out {out} cannot be written"
    if not out.exists() and not os.access(parent, os.W_OK | os.X_OK):
        return f"--out {out}: the directory {parent} cannot be written"
    return None


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: BinaryIO | None = None,
    stderr: TextIO | None = None,
    sleep: Callable[[float], None] = elapsed_time.sleep,
) -> int:
    """Run the command; returns its exit code."""
    if stdout is None:
        # stdout closed by the caller (``>&-``) is None here; the body then goes nowhere, the report still does.
        stdout = sys.stdout.buffer if sys.stdout is not None else None
    stderr = sys.stderr if stderr is None else stderr
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exit_:
        return EXIT_ANSWERED if exit_.code == 0 else EXIT_USAGE
    if args.timeout <= 0 or args.max_bytes <= 0 or args.max_wait < 0:
        print("read-page: --timeout and --max-bytes must be positive, --max-wait zero or more", file=stderr)
        return EXIT_USAGE
    if args.out is not None and (problem := _unwritable(args.out)) is not None:
        print(f"read-page: {problem}; nothing was sent", file=stderr)
        return EXIT_USAGE
    try:
        code, report, body = read_page(
            args.url, timeout=args.timeout, max_bytes=args.max_bytes, max_wait_seconds=args.max_wait, sleep=sleep
        )
    except HostPolicyError as exc:
        print(f"read-page: the Host Policy cannot be loaded, so nothing was sent: {exc}", file=stderr)
        return EXIT_NO_ANSWER
    if code == EXIT_ANSWERED and args.out is not None:
        try:
            args.out.write_bytes(body)
        except OSError as exc:
            report["error"] = f"the body could not be written to --out: {_named(exc)}"
            print(json.dumps(report, ensure_ascii=False), file=stderr, flush=True)
            return EXIT_NO_ANSWER
        report["out"] = str(args.out)
    print(json.dumps(report, ensure_ascii=False), file=stderr, flush=True)
    if code == EXIT_ANSWERED and args.out is None and stdout is not None:
        return _write_body(stdout, body, stderr)
    return code


def _write_body(stdout: BinaryIO, body: bytes, stderr: TextIO) -> int:
    """Write *body*; a reader that closed stdout early (``| head``) ends the output quietly, exit 0.

    Any other failure to write (a full device) keeps the report already printed, says so in one more line and
    is :data:`EXIT_NO_ANSWER`: the body did not arrive.
    """
    try:
        stdout.write(body)
        stdout.flush()
    except OSError as exc:
        # Point stdout at /dev/null, so the interpreter's own flush at exit raises nothing more.
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, stdout.fileno())
        except (OSError, ValueError, AttributeError):
            pass
        if isinstance(exc, BrokenPipeError):
            return EXIT_ANSWERED
        print(f"read-page: the body could not be written to stdout: {_named(exc)}", file=stderr, flush=True)
        return EXIT_NO_ANSWER
    return EXIT_ANSWERED


if __name__ == "__main__":
    raise SystemExit(main())

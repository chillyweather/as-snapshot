"""A child process that sends through a Web Door on a test policy, for the tests of #1391.

Run as ``python tests/web_door_child.py '<json>'`` with ``AUTOSCOUT_WEB_DOOR_DIR``
in its environment; without it the child refuses to start, so it can never
touch the machine's own directory. It never connects anywhere: the door's
transport is a fake that records each request's wall-clock start and finish,
one JSON line per request, and the socket functions refuse every connection
and name lookup. It ends itself after ``LIFETIME_SECONDS`` whatever the
parent does (``SIGALRM``).

The JSON names the ``policy`` (a Host Policy document), the ``url``, the
``mode`` and the files it writes. With ``go``, the child writes ``started``
once it has imported the door and waits for the ``go`` file before it acts,
so the parent decides when the child's requests overlap its own.

- ``send``: send ``requests`` requests with ``delay`` declared; each request
  lasts ``work_seconds``. The waits the door asked for are recorded.
- ``lease``: take a lease on the URL (``delay``), send ``requests`` requests
  inside it, write ``ready``, hold it ``hold_seconds`` (until killed when
  absent), record the time it lets go, and end.
- ``hang-in-wait``: send one request whose wait writes ``ready`` and sleeps
  until killed, so the process dies while the door waits for it.
- ``raise-in-wait``: send one request whose wait raises; nothing is sent.
- ``hang-in-transport``: send one request whose transport records its start,
  writes ``ready`` and sleeps until killed: the process dies in flight.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any
from urllib.request import Request

LIFETIME_SECONDS = 60
WEB_DOOR_DIR_ENV = "AUTOSCOUT_WEB_DOOR_DIR"


def _refuse(*_args: Any, **_kwargs: Any) -> Any:
    raise OSError("the #1391 test child never connects")


def _no_network() -> None:
    socket.socket.connect = _refuse  # type: ignore[method-assign]
    socket.socket.connect_ex = _refuse  # type: ignore[method-assign]
    socket.getaddrinfo = _refuse
    socket.create_connection = _refuse


def _append(path: Path, record: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def _wait_for(path: Path) -> None:
    while not path.exists():
        time.sleep(0.005)


class _Deadline(Exception):
    """The child's wait refused: its caller's deadline."""


def main(arguments: dict[str, Any]) -> int:
    if not os.environ.get(WEB_DOOR_DIR_ENV, "").strip():
        print(f"refusing to start without {WEB_DOOR_DIR_ENV}", file=sys.stderr)
        return 3
    signal.alarm(LIFETIME_SECONDS)
    _no_network()
    from autoscout import web_door
    from autoscout.host_policy import parse_policy

    record = Path(arguments["record"])
    pid = os.getpid()
    work = float(arguments.get("work_seconds", 0.0))
    ready = Path(arguments["ready"])
    mode = arguments["mode"]

    class _Response:
        def read(self) -> bytes:
            return b"ok"

        def close(self) -> None:
            pass

    def transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
        start = time.time()
        if mode == "hang-in-transport":
            _append(record, {"pid": pid, "url": request.full_url, "start": start, "in_flight": True})
            ready.write_text("in flight", encoding="utf-8")
            time.sleep(LIFETIME_SECONDS)
        time.sleep(work)
        _append(record, {"pid": pid, "url": request.full_url, "start": start, "finish": time.time()})
        return _Response()

    web_door.transport = transport  # type: ignore[assignment]
    door = web_door.WebDoor(parse_policy(arguments["policy"]))
    owner = object()
    url = arguments["url"]
    delay = float(arguments.get("delay", 0.0))

    def waited(seconds: float) -> None:
        _append(record, {"pid": pid, "wait": seconds})
        time.sleep(seconds)

    def hang(seconds: float) -> None:
        ready.write_text("waiting", encoding="utf-8")
        time.sleep(LIFETIME_SECONDS)

    def refuse(seconds: float) -> None:
        _append(record, {"pid": pid, "refused_wait": seconds})
        raise _Deadline(seconds)

    if arguments.get("go"):
        Path(arguments["started"]).write_text("started", encoding="utf-8")
        _wait_for(Path(arguments["go"]))

    if mode == "send":
        for index in range(int(arguments.get("requests", 1))):
            door.send(Request(f"{url}{index}"), owner=owner, wait=waited, timeout=5, delay_seconds=delay)
    elif mode == "lease":
        with door.lease(url, delay, owner=owner, wait=waited):
            for index in range(int(arguments.get("requests", 0))):
                door.send(Request(f"{url}{index}"), owner=owner, wait=waited, timeout=5, delay_seconds=delay)
            ready.write_text("holding", encoding="utf-8")
            time.sleep(float(arguments.get("hold_seconds", LIFETIME_SECONDS)))
            _append(record, {"pid": pid, "released": time.time()})
    elif mode == "hang-in-wait":
        door.send(Request(url), owner=owner, wait=hang, timeout=5, delay_seconds=delay)
    elif mode == "raise-in-wait":
        try:
            door.send(Request(url), owner=owner, wait=refuse, timeout=5, delay_seconds=delay)
        except _Deadline:
            pass
    elif mode == "hang-in-transport":
        door.send(Request(url), owner=owner, wait=waited, timeout=5, delay_seconds=delay)
    else:
        raise SystemExit(f"unknown mode {mode!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main(json.loads(sys.argv[1])))

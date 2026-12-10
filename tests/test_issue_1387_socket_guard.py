"""The suite's socket guard: no test reaches a host other than this machine (#1387).

The guard lives in ``tests/conftest.py``. A refused connection fails the test
that made it, so the refusals are shown on a small suite run in a subprocess
with a copy of the conftest, as ``test_issue_1119_temporary_directory`` does.
Every address it tries is refused before any packet leaves: 192.0.2.1 is a
documentation address, and ``example.com`` is never looked up.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

_GUARDED_SUITE = """
import socket
import urllib.error
import urllib.request

import pytest


def test_connect_outside():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as outside:
        outside.connect(("192.0.2.1", 80))


def test_connect_ex_outside():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as outside:
        outside.connect_ex(("192.0.2.1", 80))


def test_swallowed_connection():
    try:
        socket.create_connection(("192.0.2.1", 80), timeout=1)
    except OSError:
        pass


def test_swallowed_lookup():
    try:
        socket.getaddrinfo("example.com", 443)
    except OSError:
        pass


def test_swallowed_page_fetch():
    try:
        urllib.request.urlopen("http://192.0.2.1/page", timeout=1)
    except urllib.error.URLError:
        pass


@pytest.fixture
def reaches_out_at_teardown():
    yield
    try:
        socket.create_connection(("192.0.2.1", 80), timeout=1)
    except OSError:
        pass


def test_teardown_outside(reaches_out_at_teardown):
    pass


def test_loopback():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        with socket.create_connection(("localhost", server.getsockname()[1]), timeout=5):
            pass
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
            client.connect(server.getsockname())
"""


def test_a_connection_outside_this_machine_fails_the_test_even_when_swallowed(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "conftest.py").write_text((REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    (suite / "test_guarded.py").write_text(_GUARDED_SUITE, encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if not name.startswith("PYTEST_")}

    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "--rootdir", str(suite), str(suite)],
        cwd=suite,
        env=env,
        capture_output=True,
        text=True,
    )

    # -rA prints one line per outcome; a test whose teardown fails has two, PASSED and ERROR.
    outcomes = {
        (line.split()[0], line.split()[1].split("::")[1])
        for line in result.stdout.splitlines()
        if line.split()[:1] in (["PASSED"], ["FAILED"], ["ERROR"]) and "::" in line
    }
    assert outcomes == {
        ("FAILED", "test_connect_outside"),
        ("FAILED", "test_connect_ex_outside"),
        ("FAILED", "test_swallowed_connection"),
        ("FAILED", "test_swallowed_lookup"),
        ("FAILED", "test_swallowed_page_fetch"),
        ("PASSED", "test_teardown_outside"),
        ("ERROR", "test_teardown_outside"),
        ("PASSED", "test_loopback"),
    }, result.stdout + result.stderr
    assert "192.0.2.1:80" in result.stdout
    assert "'example.com'" in result.stdout


def test_a_loopback_and_a_unix_socket_connection_still_work(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        with socket.create_connection(server.getsockname(), timeout=5) as client:
            accepted, _ = server.accept()
            with accepted:
                client.sendall(b"ping")
                assert accepted.recv(4) == b"ping"
    with tempfile.TemporaryDirectory() as directory:
        # A relative name: a Unix socket path is limited to 107 bytes, and the
        # code gate's temporary directory under ~/.cache is long enough to pass it.
        monkeypatch.chdir(directory)
        path = "guard.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(path)
            server.listen()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(path)

"""Issue #1247: the collector's TLS stack is pinned, checked and named in every refusal.

Verso's Shopify edge refused the server's Python, linked to OpenSSL 3.0.13,
with HTTP 429 on the first request of every night. These tests cover the
warn-only Stage 0 check of the OpenSSL series, the client stack and the
first-request marker a refusal carries through capture, check-sources and
probe-source, and the launcher that builds the .venv on a uv-managed Python.
Every request is an injected opener; no test touches the network.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from datetime import date
from email.message import Message
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest

from autoscout.client_stack import CLIENT_TLS_FIELD
from autoscout.client_stack import FIRST_REQUEST_FIELD
from autoscout.client_stack import FIRST_REQUEST_REFUSAL_HINT
from autoscout.client_stack import SOURCE_REACHED_FIELD
from autoscout.client_stack import client_tls
from autoscout.git_envelope import GUARD_FILENAME
from autoscout.source_check import check_sources
from autoscout.source_collectors import CollectorRunError
from autoscout.source_collectors import fetch_agent_source_page
from autoscout.source_collectors.agent_fetch import _blocked_http_error
from autoscout.source_probe import _client_refusal
from autoscout.source_probe import _HTTPObservation
from autoscout.source_probe import run_source_candidate_probe
from autoscout.toolchain_preflight import TLS_CLIENT_OPENSSL_BELOW_FLOOR
from autoscout.toolchain_preflight import TLS_CLIENT_OPENSSL_FLOOR
from autoscout.toolchain_preflight import build_stage_zero_result
from autoscout.toolchain_preflight import probe_tls_client
from tests.door_fakes import DoorSeam
from tests.test_issue_1005_capture_retry import DETAIL_ROWS
from tests.test_issue_1005_capture_retry import FakeClock
from tests.test_issue_1005_capture_retry import FakeResponse
from tests.test_issue_1005_capture_retry import FakeSleep
from tests.test_issue_1005_capture_retry import ScriptedOpener
from tests.test_issue_1005_capture_retry import capture
from tests.test_issue_1005_capture_retry import detail_route_source as detail_route_source_for_retry
from tests.test_issue_1005_capture_retry import list_html
from tests.test_issue_1005_capture_retry import run_for
from tests.test_issue_1005_capture_retry import single_page_source
from tests.test_issue_1005_capture_retry import write_config
from tests.test_issue_1163_partial_detail_pages import _install_site
from tests.test_issue_1163_partial_detail_pages import _source as detail_route_source

REPO_ROOT = Path(__file__).resolve().parents[1]

# --- Stage 0: the TLS client check ---------------------------------------------


def _floor_and_above() -> tuple[int, ...]:
    return (*TLS_CLIENT_OPENSSL_FLOOR, 5, 0, 15)


def test_an_openssl_at_the_floor_passes() -> None:
    result = probe_tls_client(
        python_version="3.12.13", openssl_version="OpenSSL 3.5.5 27 Jan 2026", openssl_version_info=_floor_and_above()
    )

    assert result["status"] == "pass"
    assert result["python"] == "3.12.13"
    assert result["openssl"] == "OpenSSL 3.5.5 27 Jan 2026"


def test_the_server_openssl_of_the_verso_refusal_is_degraded_and_names_both_versions() -> None:
    result = probe_tls_client(
        python_version="3.12.3", openssl_version="OpenSSL 3.0.13 30 Jan 2024", openssl_version_info=(3, 0, 13, 0, 15)
    )

    assert result["status"] == "degraded"
    assert result["reason_code"] == TLS_CLIENT_OPENSSL_BELOW_FLOOR
    assert "3.12.3" in result["message"]
    assert "OpenSSL 3.0.13 30 Jan 2024" in result["message"]


def test_a_degraded_tls_client_never_changes_the_stage_status() -> None:
    degraded = probe_tls_client(openssl_version_info=(3, 0, 13, 0, 15))

    stage = build_stage_zero_result({"status": "pass"}, {"status": "pass"}, degraded)

    assert stage["overall_status"] == "pass"
    assert stage["tls_client"]["status"] == "degraded"


def test_the_stage_records_this_interpreters_stack_by_default() -> None:
    stage = build_stage_zero_result({"status": "pass"}, {"status": "pass"})

    assert stage["tls_client"]["python"] == client_tls()["python"]
    assert stage["tls_client"]["openssl"] == client_tls()["openssl"]


# --- The live fetch: client stack and first-request marker ---------------------


def test_a_blocked_http_error_carries_the_client_stack() -> None:
    error = _blocked_http_error(429, Message(), first_request=True)

    assert error.debug_metadata[CLIENT_TLS_FIELD] == client_tls()
    assert error.debug_metadata[FIRST_REQUEST_FIELD] is True


def test_a_429_on_the_first_request_is_marked_first(door_seam: DoorSeam, monkeypatch: pytest.MonkeyPatch) -> None:
    def opener(request: Any, timeout: float) -> Any:
        raise HTTPError(request.full_url, 429, "Too Many Requests", Message(), None)

    door_seam.opener(opener)

    with pytest.raises(CollectorRunError) as raised:
        fetch_agent_source_page(Path("."), Path("."), single_page_source(), reference_date=date(2026, 11, 8))

    debug = raised.value.debug_metadata
    assert debug["safe_failure_status"] == "source_blocked"
    assert debug[CLIENT_TLS_FIELD] == client_tls()
    assert debug[FIRST_REQUEST_FIELD] is True


def test_a_429_after_an_earlier_success_is_not_marked_first(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_site(monkeypatch, {2: "http_429"})

    with pytest.raises(CollectorRunError) as raised:
        fetch_agent_source_page(Path("."), Path("."), detail_route_source(), reference_date=date(2026, 8, 24))

    assert len(calls) > 1
    assert raised.value.debug_metadata[CLIENT_TLS_FIELD] == client_tls()
    assert raised.value.debug_metadata[FIRST_REQUEST_FIELD] is False


def test_a_challenge_on_a_detail_page_carries_the_client_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_site(monkeypatch, {2: "challenge_header_200"})

    with pytest.raises(CollectorRunError) as raised:
        fetch_agent_source_page(Path("."), Path("."), detail_route_source(), reference_date=date(2026, 8, 24))

    assert raised.value.debug_metadata["bot_challenge"] is True
    assert raised.value.debug_metadata[CLIENT_TLS_FIELD] == client_tls()
    assert raised.value.debug_metadata[FIRST_REQUEST_FIELD] is False


class _SiteOpener(ScriptedOpener):
    """The scripted list page, with two more steps.

    - ``("ok_then_detail_timeout", seconds)``: serve the list page, then the
      next detail page times out, so the attempt fails after a request got
      through;
    - ``("bad_shape", seconds)``: serve a page with the expected heading and
      no rows, so the attempt fails on the page after it got through.
    """

    detail_timeouts = 0

    def _open(self, request: Any, timeout: float) -> FakeResponse:
        if request.full_url.rsplit("/", 1)[-1].isdigit() and self.detail_timeouts:
            self.detail_timeouts -= 1
            self.clock.advance(1.0)
            raise TimeoutError("fake socket timeout")
        if not self.steps or self.steps[0][0] not in {"ok_then_detail_timeout", "bad_shape"}:
            return super()._open(request, timeout)
        self.urls.append(request.full_url)
        self.timeouts.append(timeout)
        kind, seconds = self.steps.pop(0)
        self.clock.advance(float(seconds))
        if kind == "ok_then_detail_timeout":
            self.detail_timeouts = 1
            return FakeResponse(request.full_url, list_html(self.list_rows))
        return FakeResponse(request.full_url, list_html(0))


def _retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: list[tuple[Any, ...]], *, detail_route: bool = False
) -> dict[str, Any]:
    clock = FakeClock()
    source = detail_route_source_for_retry() if detail_route else single_page_source()
    opener = _SiteOpener(monkeypatch, clock, steps)
    if detail_route:
        opener.list_rows = DETAIL_ROWS

    result = capture(tmp_path, clock, FakeSleep(clock), [source])

    run = run_for(result, source["name"])
    assert len(run["capture_attempts"]) == 2
    return run


def _attempt_markers(run: dict[str, Any]) -> list[bool | None]:
    return [attempt.get(FIRST_REQUEST_FIELD) for attempt in run["capture_attempts"]]


def test_a_refusal_on_both_attempts_first_requests_is_marked_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _retried(tmp_path, monkeypatch, [("429", 5), ("429", 5)])

    assert run["status"] == "skipped"
    assert run["debug_metadata"][FIRST_REQUEST_FIELD] is True
    assert _attempt_markers(run) == [True, True]


def test_a_refused_retry_after_a_timeout_with_no_response_is_marked_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _retried(tmp_path, monkeypatch, [("timeout_after", 1.0), ("429", None)])

    assert run["status"] == "skipped"
    assert run["debug_metadata"][FIRST_REQUEST_FIELD] is True
    assert _attempt_markers(run) == [None, True]


def test_a_refused_retry_after_a_timeout_past_a_served_page_is_not_marked_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _retried(tmp_path, monkeypatch, [("ok_then_detail_timeout", 1.0), ("429", None)], detail_route=True)

    assert run["status"] == "skipped"
    assert run["capture_attempts"][0]["safe_failure_status"] == "request_timeout"
    assert run["debug_metadata"][FIRST_REQUEST_FIELD] is False
    assert _attempt_markers(run) == [None, True]


def test_a_retry_that_got_through_and_failed_on_the_page_carries_no_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _retried(tmp_path, monkeypatch, [("429", 5), ("bad_shape", 1.0)])

    assert run["status"] == "failed"
    assert run["debug_metadata"]["safe_failure_status"] not in {"", "source_blocked"}
    assert FIRST_REQUEST_FIELD not in run["debug_metadata"]
    assert _attempt_markers(run) == [True, None]


def test_a_retry_that_times_out_carries_no_marker_and_the_first_attempt_keeps_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _retried(tmp_path, monkeypatch, [("429", 5), ("timeout_after", 1.0)])

    assert run["status"] == "failed"
    assert FIRST_REQUEST_FIELD not in run["debug_metadata"]
    assert _attempt_markers(run) == [True, None]


def test_a_retry_that_captures_carries_no_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = _retried(tmp_path, monkeypatch, [("429", 5), ("ok", 1.0)])

    assert run["status"] == "codex-captured"
    assert FIRST_REQUEST_FIELD not in run["debug_metadata"]
    assert SOURCE_REACHED_FIELD not in run["debug_metadata"]


def test_a_failure_before_any_response_says_the_source_was_not_reached(
    door_seam: DoorSeam, monkeypatch: pytest.MonkeyPatch
) -> None:
    def opener(request: Any, timeout: float) -> Any:
        raise TimeoutError("fake socket timeout")

    door_seam.opener(opener)

    with pytest.raises(CollectorRunError) as raised:
        fetch_agent_source_page(Path("."), Path("."), single_page_source(), reference_date=date(2026, 11, 8))

    assert raised.value.debug_metadata[SOURCE_REACHED_FIELD] is False


def test_a_failure_after_a_served_page_says_the_source_was_reached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _install_site(monkeypatch, {2: "http_429"})

    with pytest.raises(CollectorRunError) as raised:
        fetch_agent_source_page(Path("."), Path("."), detail_route_source(), reference_date=date(2026, 8, 24))

    assert len(calls) > 1
    assert raised.value.debug_metadata[SOURCE_REACHED_FIELD] is True


# --- check-sources and probe-source ---------------------------------------------


def test_check_sources_names_the_client_stack_of_a_refused_source(
    door_seam: DoorSeam, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def opener(request: Any, timeout: float) -> Any:
        raise HTTPError(request.full_url, 403, "Forbidden", Message(), None)

    door_seam.opener(opener)
    config = write_config(tmp_path, [single_page_source()])

    check_sources(config, live=True, effective_date="2026-11-08")

    out = capsys.readouterr().out
    assert client_tls()["python"] in out
    assert client_tls()["openssl"] in out
    assert FIRST_REQUEST_REFUSAL_HINT in out


class _ProbeResponse:
    def __init__(self, url: str) -> None:
        self.status = 200
        self.url = url
        self.headers = Message()

    def geturl(self) -> str:
        return self.url

    def read(self, size: int) -> bytes:
        return b""

    def close(self) -> None:
        return None


def _probe(tmp_path: Path, refused_methods: set[str]) -> dict[str, Any]:
    def opener(request: Any, timeout: float) -> Any:
        if request.get_method() in refused_methods:
            raise HTTPError(request.full_url, 429, "Too Many Requests", Message(), None)
        return _ProbeResponse(request.full_url)

    with pytest.MonkeyPatch.context() as patch:
        DoorSeam(patch).opener(opener)
        report, _code = run_source_candidate_probe(["https://refusing.test/list"], ledger_path=tmp_path / "ledger.json")
    result: dict[str, Any] = report["candidates"][0]
    return result


def test_probe_source_marks_a_refused_first_request(tmp_path: Path) -> None:
    refusal = _probe(tmp_path, {"HEAD"})["client_refusal"]

    assert refusal[CLIENT_TLS_FIELD] == client_tls()
    assert refusal[FIRST_REQUEST_FIELD] is True


def test_probe_source_marks_a_refusal_after_the_head_answered(tmp_path: Path) -> None:
    refusal = _probe(tmp_path, {"GET"})["client_refusal"]

    assert refusal[CLIENT_TLS_FIELD] == client_tls()
    assert refusal[FIRST_REQUEST_FIELD] is False


def test_a_refusal_after_a_head_with_no_response_is_marked_first() -> None:
    # The probe stops today after a HEAD with no response; the rule holds for any order of requests.
    refusal = _client_refusal(_HTTPObservation(error="timed out"), _HTTPObservation(status=429, error="HTTP 429"))

    assert refusal is not None
    assert refusal[FIRST_REQUEST_FIELD] is True


def test_probe_source_adds_nothing_when_nothing_was_refused(tmp_path: Path) -> None:
    assert "client_refusal" not in _probe(tmp_path, set())


# --- ./scripts/setup-venv ------------------------------------------------------

FAKE_UV = """#!/usr/bin/env bash
echo "$*" >>"${FAKE_LOG}"
case "$1 $2" in
    "python install") exit 0 ;;
    "python find") echo "${FAKE_PYTHON}"; exit 0 ;;
esac
if [[ "$1" == "venv" ]]; then
    target="${@: -1}"
    mkdir -p "${target}/bin"
    cp "${FAKE_PYTHON}" "${target}/bin/python"
    exit 0
fi
exit 1
"""

FAKE_PYTHON = """#!/usr/bin/env bash
case "$*" in
    *"-m pip"*) exit "${FAKE_PIP_EXIT:-0}" ;;
    *setup_extras*) echo dev ;;
    *autoscout.__file__*) echo "${FAKE_ROOT}" ;;
    *weekly_run_in_progress*) exec "${REAL_PYTHON}" "$@" ;;
    *) echo "fake python" ;;
esac
"""

# Reports every unit inactive, except FAKE_ACTIVE_UNIT, which is running.
FAKE_SYSTEMCTL = """#!/usr/bin/env bash
if [[ -n "${FAKE_ACTIVE_UNIT:-}" && "$*" == *"${FAKE_ACTIVE_UNIT}"* ]]; then
    echo activating
    exit 3
fi
echo inactive
exit 3
"""


def _executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _checkout(tmp_path: Path) -> Path:
    """A checkout holding the launcher, the project's .python-version and its code, with a .venv to keep."""
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "autoscout").symlink_to(REPO_ROOT / "autoscout", target_is_directory=True)
    shutil.copy2(REPO_ROOT / "scripts" / "setup-venv", root / "scripts" / "setup-venv")
    shutil.copy2(REPO_ROOT / ".python-version", root / ".python-version")
    (root / ".venv").mkdir()
    (root / ".venv" / "marker").write_text("old", encoding="utf-8")
    return root.resolve()


def _setup_venv(root: Path, *args: str, path: str, **env: str) -> subprocess.CompletedProcess[str]:
    bash = shutil.which("bash")
    assert bash is not None
    return subprocess.run(
        [bash, str(root / "scripts" / "setup-venv"), *args],
        cwd=root,
        env={"PATH": path, "HOME": os.environ.get("HOME", "/"), **env},
        capture_output=True,
        text=True,
        timeout=60,
    )


def _fake_tools(tmp_path: Path, root: Path) -> tuple[str, dict[str, str]]:
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    _executable(bin_dir / "uv", FAKE_UV)
    _executable(bin_dir / "systemctl", FAKE_SYSTEMCTL)
    _executable(tmp_path / "fake-python", FAKE_PYTHON)
    env = {
        "FAKE_LOG": str(tmp_path / "uv.log"),
        "FAKE_PYTHON": str(tmp_path / "fake-python"),
        "FAKE_ROOT": str(root),
        # The guard check runs the checkout's own code.
        "REAL_PYTHON": sys.executable,
    }
    return f"{bin_dir}{os.pathsep}{os.environ['PATH']}", env


def test_setup_venv_refuses_without_uv_and_changes_nothing(tmp_path: Path) -> None:
    root = _checkout(tmp_path)

    completed = _setup_venv(root, path=str(tmp_path / "empty-path"))

    assert completed.returncode == 1
    assert (root / ".venv" / "marker").read_text(encoding="utf-8") == "old"


def test_setup_venv_dry_run_prints_a_managed_python_plan_and_runs_nothing(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    path, env = _fake_tools(tmp_path, root)

    completed = _setup_venv(root, "--dry-run", path=path, **env)

    assert completed.returncode == 0, completed.stderr
    version = (REPO_ROOT / ".python-version").read_text(encoding="utf-8").strip()
    assert f"uv venv --seed --managed-python --python {version}" in completed.stdout
    assert not (tmp_path / "uv.log").exists()
    assert (root / ".venv" / "marker").read_text(encoding="utf-8") == "old"


def test_setup_venv_keeps_the_old_venv_as_previous(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    (root / ".venv.previous").mkdir()
    (root / ".venv.previous" / "marker").write_text("older", encoding="utf-8")
    path, env = _fake_tools(tmp_path, root)

    completed = _setup_venv(root, path=path, **env)

    assert completed.returncode == 0, completed.stderr
    assert (root / ".venv" / "bin" / "python").is_file()
    assert not (root / ".venv" / "marker").exists()
    assert (root / ".venv.previous" / "marker").read_text(encoding="utf-8") == "old"
    assert not (root / ".venv.setup-old").exists()
    assert "--managed-python" in (tmp_path / "uv.log").read_text(encoding="utf-8")


def test_setup_venv_puts_the_old_venv_back_when_the_install_fails(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    (root / ".venv.previous").mkdir()
    (root / ".venv.previous" / "marker").write_text("older", encoding="utf-8")
    path, env = _fake_tools(tmp_path, root)

    completed = _setup_venv(root, path=path, FAKE_PIP_EXIT="1", **env)

    assert completed.returncode != 0
    assert (root / ".venv" / "marker").read_text(encoding="utf-8") == "old"
    assert (root / ".venv.previous" / "marker").read_text(encoding="utf-8") == "older"
    assert not (root / ".venv.setup-old").exists()


def test_setup_venv_refuses_while_an_interrupted_runs_venv_is_aside(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    (root / ".venv.setup-old").mkdir()
    path, env = _fake_tools(tmp_path, root)

    completed = _setup_venv(root, path=path, **env)

    assert completed.returncode == 1
    assert (root / ".venv" / "marker").read_text(encoding="utf-8") == "old"
    assert (root / ".venv.setup-old").is_dir()
    assert not (tmp_path / "uv.log").exists()


@pytest.mark.parametrize(
    "unit",
    [
        "autoscout-run.service",
        "autoscout-run-retry.service",
        "autoscout-kirkus.service",
        "autoscout-amazon-lists.service",
    ],
)
def test_setup_venv_refuses_while_a_nightly_unit_runs(tmp_path: Path, unit: str) -> None:
    root = _checkout(tmp_path)
    path, env = _fake_tools(tmp_path, root)

    completed = _setup_venv(root, path=path, FAKE_ACTIVE_UNIT=unit, **env)

    assert completed.returncode == 1
    assert f"{unit} is activating" in completed.stderr
    assert (root / ".venv" / "marker").read_text(encoding="utf-8") == "old"
    assert not (root / ".venv.setup-old").exists()
    assert not (tmp_path / "uv.log").exists()


def test_setup_venv_refuses_while_the_weekly_run_guard_is_held(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    # This test's own process is alive, and it is not the one checking the guard.
    (root / GUARD_FILENAME).write_text(str(os.getpid()), encoding="utf-8")
    path, env = _fake_tools(tmp_path, root)

    completed = _setup_venv(root, path=path, **env)

    assert completed.returncode == 1
    assert (root / ".venv" / "marker").read_text(encoding="utf-8") == "old"
    assert not (root / ".venv.setup-old").exists()
    assert "venv" not in (tmp_path / "uv.log").read_text(encoding="utf-8").split()


def test_setup_venv_refuses_when_the_weekly_run_guard_cannot_be_read(tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    path, env = _fake_tools(tmp_path, root)
    false = shutil.which("false")
    assert false is not None

    completed = _setup_venv(root, path=path, **{**env, "REAL_PYTHON": false})

    assert completed.returncode == 1
    assert (root / ".venv" / "marker").read_text(encoding="utf-8") == "old"
    assert not (root / ".venv.setup-old").exists()
    assert "venv" not in (tmp_path / "uv.log").read_text(encoding="utf-8").split()

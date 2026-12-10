"""The run server's timer for the Amazon list pass (#1325, parent #1317).

A timer starts ``./scripts/collect-amazon-lists --scheduled`` at 00:40
Asia/Jerusalem, Tuesday to Saturday, through the wrapper, as the Kirkus pass is
started. A pass that systemd stops, or that ends without its own exit code, gets
the stopped report; the pass takes only its own pass lock, never the run lock.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from autoscout.amazon_list_pass import load_settings
from autoscout.git_envelope import GUARD_FILENAME
from tests.test_issue_1065_nightly_schedule import _minutes
from tests.test_issue_1162_git_time_limits import _timeout_start_seconds
from tests.test_issue_1175_stopped_run_report import UNIT_JOBS
from tests.test_issue_1175_stopped_run_report import _end
from tests.test_issue_1175_stopped_run_report import _shown
from tests.test_issue_1175_stopped_run_report import _stopped
from tests.test_issue_1175_stopped_run_report import _unit
from tests.test_issue_1175_stopped_run_report import report_needed

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY = REPO_ROOT / "deploy" / "server"
WRAPPER = DEPLOY / "autoscout-scheduled-run"
TIMER = "autoscout-amazon-lists.timer"
SERVICE = "autoscout-amazon-lists.service"
JOB = "amazon-lists"
ALLOWANCE_SECONDS = load_settings(REPO_ROOT / "configs" / "amazon-best-sellers.json").pass_allowance_seconds


# ── The timer and the service ──────────────────────────────────────────────


def test_the_timer_starts_the_pass_at_00_40_jerusalem_tuesday_to_saturday_and_never_a_missed_one():
    # A deliberate tripwire: the schedule is the parent's "Schedule" decision (#1317).
    timer = _unit(TIMER)
    assert timer["OnCalendar"] == ["Tue..Sat *-*-* 00:40 Asia/Jerusalem"]
    # As the Kirkus timer: a machine powered on later starts no missed pass.
    assert timer["Persistent"] == _unit("autoscout-kirkus.timer")["Persistent"] == ["false"]
    assert timer["WantedBy"] == ["timers.target"]


def test_the_pass_shares_the_runs_date_and_ends_its_allowance_before_the_run():
    _, _, time, _ = _unit(TIMER)["OnCalendar"][0].split()
    hours, minutes = time.split(":")
    amazon = int(hours) * 60 + int(minutes)
    run = _minutes("autoscout-run.timer")

    assert 0 <= amazon < run
    assert run - amazon >= ALLOWANCE_SECONDS / 60


def test_the_service_limit_is_above_the_pass_allowance_and_ends_before_the_next_pass():
    limit = _timeout_start_seconds(DEPLOY / SERVICE)

    assert limit > 2 * ALLOWANCE_SECONDS
    assert limit < 20 * 3600


def test_the_service_starts_the_pass_through_the_wrapper_like_the_kirkus_pass_and_hands_its_failure_on():
    service, kirkus = _unit(SERVICE), _unit("autoscout-kirkus.service")

    assert UNIT_JOBS[SERVICE] == JOB
    assert service["Type"] == ["oneshot"]
    assert service["ExecStart"] == [f"%h/.local/bin/autoscout-scheduled-run {JOB}"]
    assert service["OnFailure"] == ["autoscout-stopped@%n.service"]
    assert service["WorkingDirectory"] == kirkus["WorkingDirectory"]
    assert service["Environment"] == kirkus["Environment"]
    assert "TZ=Asia/Jerusalem" in service["Environment"]


# ── The wrapper ────────────────────────────────────────────────────────────


def _fake_repo(tmp_path: Path, exit_code: int) -> tuple[Path, Path]:
    """A checkout whose launchers record their name and arguments; the Amazon pass exits *exit_code*."""
    repo, calls = tmp_path / "repo", tmp_path / "calls.txt"
    (repo / "scripts").mkdir(parents=True)
    for name in ("run-weekly", "doctor", "collect-kirkus", "collect-amazon-lists"):
        code = exit_code if name == "collect-amazon-lists" else 0
        script = repo / "scripts" / name
        script.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "$CALLS"\nexit {code}\n', encoding="utf-8")
        script.chmod(0o755)
    calls.write_text("", encoding="utf-8")
    return repo, calls


def _wrapper(tmp_path: Path, repo: Path, calls: Path, *args: str) -> subprocess.CompletedProcess[str]:
    environ = {key: value for key, value in os.environ.items() if not key.startswith(("AUTOSCOUT_", "PYTHON"))}
    environ.pop("INVOCATION_ID", None)
    environ.update(AUTOSCOUT_SCHEDULED_REPO=str(repo), CALLS=str(calls), HOME=str(tmp_path / "home"))
    return subprocess.run(["bash", str(WRAPPER), *args], env=environ, capture_output=True, text=True, check=False)


@pytest.mark.parametrize("exit_code", [0, 2])
def test_the_wrapper_runs_the_scheduled_pass_and_keeps_its_exit_code(tmp_path, exit_code):
    repo, calls = _fake_repo(tmp_path, exit_code)

    done = _wrapper(tmp_path, repo, calls, JOB)

    assert done.returncode == exit_code, done.stdout + done.stderr
    assert calls.read_text(encoding="utf-8").splitlines() == ["collect-amazon-lists --scheduled"]
    assert "=== collect-amazon-lists started " in done.stdout
    assert f"=== collect-amazon-lists exit code {exit_code} at " in done.stdout


def test_the_wrapper_logs_the_pass_beside_the_others_and_links_the_newest(tmp_path):
    repo, calls = _fake_repo(tmp_path, 0)

    _wrapper(tmp_path, repo, calls, JOB)

    logs = tmp_path / "home" / ".local" / "state" / "autoscout"
    written = sorted(path.name for path in logs.glob(f"{JOB}-*.log"))
    assert len(written) == 1
    assert (logs / f"latest-{JOB}.log").resolve() == (logs / written[0]).resolve()
    assert "collect-amazon-lists" in (logs / written[0]).read_text(encoding="utf-8")


def test_the_pass_takes_no_run_lock_and_runs_while_the_search_holds_it(tmp_path):
    repo, calls = _fake_repo(tmp_path, 0)
    # The search's run lock, held by a live process and fresh.
    lock = repo / GUARD_FILENAME
    lock.write_text(str(os.getpid()), encoding="utf-8")
    before = (lock.read_bytes(), lock.stat().st_mtime_ns)

    done = _wrapper(tmp_path, repo, calls, JOB)

    assert done.returncode == 0, done.stdout + done.stderr
    # The pass ran, and nothing of the search: no launcher, no run-weekly, no doctor.
    assert calls.read_text(encoding="utf-8").splitlines() == ["collect-amazon-lists --scheduled"]
    assert (lock.read_bytes(), lock.stat().st_mtime_ns) == before
    # Nothing in the unit runs before or after the wrapper either.
    assert not {"ExecStartPre", "ExecStartPost", "ExecCondition", "ExecStopPost"} & set(_unit(SERVICE))


# ── The stopped report ─────────────────────────────────────────────────────


def test_a_stopped_amazon_pass_gets_its_own_report(tmp_path):
    _, sent, _ = _stopped(tmp_path, SERVICE, shown=_shown(limit="1h"))

    assert len(sent) == 1
    subject, body = sent[0]
    assert subject == "AutoScout: сбор Amazon 2026-11-21 — остановлен"
    lines = body.splitlines()
    assert (
        lines[0] == "Сбор Amazon 2026-11-21 остановлен: systemd остановил его по пределу времени 1 ч (TimeoutStartSec)."
    )
    assert lines[1] == "Его блокировка ушла вместе с процессом; следующий сбор начнётся по расписанию."
    assert lines[-1] == "Журнал: journalctl --user -u autoscout-amazon-lists.service"


@pytest.mark.parametrize("status", ["0", "1", "2"])
def test_an_amazon_pass_that_exited_with_its_own_code_gets_none(tmp_path, status):
    environ = {"MONITOR_SERVICE_RESULT": "exit-code", "MONITOR_EXIT_CODE": "exited", "MONITOR_EXIT_STATUS": status}

    code, sent, lines = _stopped(tmp_path, SERVICE, environ=environ)

    # The unit is known and judged, not refused as an unknown one.
    assert (code, sent) == (0, [])
    assert lines == [f"{SERVICE}: отчёт этого запуска уже отправлен или не нужен."]


@pytest.mark.parametrize(
    ("end", "needed"),
    [
        (_end("timeout"), True),
        (_end("signal"), True),
        (_end("oom-kill"), True),
        # The wrapper exits with the code of a pass the kernel killed: 128 + the signal.
        (_end("exit-code", "exited", "137"), True),
        # systemd could not start the wrapper at all.
        (_end("exit-code", "exited", "203"), True),
        (_end("exit-code", "exited", "2"), False),
        (_end("exit-code", "exited", "1"), False),
    ],
)
def test_the_amazon_pass_is_reported_only_when_it_did_not_exit_with_its_own_code(tmp_path, end, needed):
    assert report_needed(JOB, end, tmp_path / "record.json") is needed


# ── A pass command the wrapper could not start ─────────────────────────────

PASS_UNITS = {
    "kirkus": ("autoscout-kirkus.service", "collect-kirkus", "Kirkus"),
    JOB: (SERVICE, "collect-amazon-lists", "Amazon"),
}


def _exited(status: int) -> dict[str, str]:
    return {"MONITOR_SERVICE_RESULT": "exit-code", "MONITOR_EXIT_CODE": "exited", "MONITOR_EXIT_STATUS": str(status)}


@pytest.mark.parametrize("job", list(PASS_UNITS))
@pytest.mark.parametrize(("breakage", "status"), [("missing", 127), ("not executable", 126)])
def test_a_pass_whose_command_could_not_be_started_gets_the_stopped_report(tmp_path, job, breakage, status):
    unit, launcher, source = PASS_UNITS[job]
    repo, calls = _fake_repo(tmp_path, 0)
    script = repo / "scripts" / launcher
    if breakage == "missing":
        script.unlink()
    else:
        script.chmod(0o644)

    done = _wrapper(tmp_path, repo, calls, job)
    # The wrapper hands on the code bash gave for the command it could not run.
    assert done.returncode == status, done.stdout + done.stderr

    code, sent, _ = _stopped(tmp_path, unit, environ=_exited(done.returncode))

    assert code == 0
    assert len(sent) == 1
    subject, body = sent[0]
    assert subject == f"AutoScout: сбор {source} 2026-11-21 — остановлен"
    assert body.splitlines()[0] == (
        f"Сбор {source} 2026-11-21 остановлен: команду сбора не удалось запустить (код {status})."
    )
    assert "убит" not in body


@pytest.mark.parametrize("job", list(PASS_UNITS))
@pytest.mark.parametrize(
    "status",
    [
        # An old wrapper left on the server that does not know the pass rejects it with 64.
        64,
        3,
        125,
        128,
    ],
)
def test_a_pass_that_exited_with_a_status_none_of_its_own_gets_the_stopped_report(tmp_path, job, status):
    unit, _, source = PASS_UNITS[job]

    assert report_needed(job, _end("exit-code", "exited", str(status)), tmp_path / "record.json") is True
    code, sent, _ = _stopped(tmp_path, unit, environ=_exited(status))

    assert code == 0
    assert len(sent) == 1
    subject, body = sent[0]
    assert subject == f"AutoScout: сбор {source} 2026-11-21 — остановлен"
    assert body.splitlines()[0] == (
        f"Сбор {source} 2026-11-21 остановлен: сбор завершился с кодом {status}, которого у сбора нет."
    )


@pytest.mark.parametrize("job", list(PASS_UNITS))
@pytest.mark.parametrize("status", [126, 127])
def test_a_pass_that_exited_126_or_127_keeps_the_could_not_be_started_wording(tmp_path, job, status):
    unit = PASS_UNITS[job][0]

    assert report_needed(job, _end("exit-code", "exited", str(status)), tmp_path / "record.json") is True
    _, sent, _ = _stopped(tmp_path, unit, environ=_exited(status))

    assert len(sent) == 1
    assert f"команду сбора не удалось запустить (код {status})" in sent[0][1]


@pytest.mark.parametrize("job", list(PASS_UNITS))
@pytest.mark.parametrize("status", [0, 1, 2])
def test_a_pass_that_exited_with_its_own_code_gets_no_report(tmp_path, job, status):
    unit = PASS_UNITS[job][0]

    assert report_needed(job, _end("exit-code", "exited", str(status)), tmp_path / "record.json") is False
    _, sent, _ = _stopped(tmp_path, unit, environ=_exited(status))
    assert sent == []


@pytest.mark.parametrize("job", ["run", "retry"])
@pytest.mark.parametrize("status", [3, 64, 126, 127])
def test_the_search_reports_any_exit_status_as_before(tmp_path, job, status):
    unit = {value: key for key, value in UNIT_JOBS.items()}[job]

    _, sent, _ = _stopped(tmp_path, unit, environ=_exited(status))

    assert len(sent) == 1
    assert f"задание завершилось с кодом {status}" in sent[0][1]

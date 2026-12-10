"""The lanes of ./scripts/check: independent steps run at the same time (#1341).

These tests drive the real launcher in a throwaway repository with a stub
interpreter whose behaviour depends on the step it is asked to run: how long
it takes, whether it fails, and whether it leaves a child process running
like pytest's xdist workers. What is under test is the order of the result
lines, the failure of the gate, and that no process outlives it.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PASS_RECORD = "autoscout-check-pass"

# The stub names each step from its arguments, logs "start <step>" and
# "end <step>", sleeps as MOCK_SLOW says ("suite=3 mypy=1") in a child process
# whose pid it records with its own (and logs "child <step>"), and fails the
# step MOCK_FAIL names. A step MOCK_AFTER names ("mypy=end:smoke,child:suite")
# first waits until each of those events is in the log, so tests order the
# lanes by events instead of by sleeping. The step MOCK_KILL_LANE names kills
# its lane's controlling process (the parent of the subshell that runs the
# step) with SIGKILL; the step MOCK_KILL_DURING names does the same once its
# child process runs, and then goes on. The step MOCK_KILL_SELF names kills
# itself with SIGKILL. The suite step writes the signals it ignores to
# MOCK_SIGINT_PROBE, when that is set.
STUB_PYTHON = r"""#!/bin/sh
if [ "$1" = "-c" ]; then
  case "$2" in
    *autoscout.__file__*) printf "%s\n" "$MOCK_REPO_ROOT";;
    *sysconfig.get_path*) printf "%s\n" "$MOCK_REPO_ROOT/.venv/bin/autoscout";;
  esac
  exit 0
fi
case "$1 $2" in
  "-m ruff") step="ruff-$3";;
  "-m mypy") step=mypy;;
  "-m autoscout.mypy_cache") step=mypy-seed;;
  "-m autoscout.long_functions") step=long-functions;;
  "-m autoscout.doc_links") step=links;;
  "-m autoscout.artifact_parity") step="compare-$4";;
  "-m pytest") case "$3" in tests/) step=suite;; *) step=state-store;; esac;;
  "-m autoscout")
    case "$3" in
      run-mvp) case "$*" in *baseline-run*) step=baseline;; *) step=comparison;; esac;;
      render-review) step=render;;
      *) step=smoke;;
    esac;;
  "--help "*) step=smoke;;
  *) exit 0;;
esac
[ -n "$MOCK_STEP_LOG" ] && echo "start $step $*" >> "$MOCK_STEP_LOG"
for spec in $MOCK_AFTER; do
  case "$spec" in
    "$step="*)
      events="${spec#*=},"
      while [ -n "$events" ]; do
        event="${events%%,*}"
        events="${events#*,}"
        until grep -qx "${event%%:*} ${event#*:}" "$MOCK_STEP_LOG"; do sleep 0.01; done
      done;;
  esac
done
echo "output of $step"
[ -n "$MOCK_SIGINT_PROBE" ] && [ "$step" = suite ] && grep "^SigIgn:" /proc/self/status > "$MOCK_SIGINT_PROBE"
[ "$step" = "$MOCK_KILL_LANE" ] && kill -KILL $(ps -o ppid= -p $PPID)
[ "$step" = "$MOCK_KILL_SELF" ] && kill -KILL $$
for spec in $MOCK_SLOW; do
  case "$spec" in
    "$step="*)
      sleep "${spec#*=}" &
      [ -n "$MOCK_PIDS" ] && echo "$$ $!" >> "$MOCK_PIDS"
      echo "child $step" >> "$MOCK_STEP_LOG"
      [ "$step" = "$MOCK_KILL_DURING" ] && kill -KILL $(ps -o ppid= -p $PPID)
      wait $!;;
  esac
done
if [ "$step" = "$MOCK_FAIL" ]; then
  echo "boom from $step"
  exit 1
fi
[ -n "$MOCK_STEP_LOG" ] && echo "end $step" >> "$MOCK_STEP_LOG"
echo "summary of $step"
exit 0
"""

ORDER_JSON = [
    "AGENTS.md size",
    "Operator doc size",
    "Operator index size",
    "Markdown links",
    "Fixture size",
    "Ruff format",
    "Ruff lint",
    "Mypy",
    "Long functions",
    "Pytest suite (json)",
    "State Store tests (sqlite)",
    "CLI smoke tests",
    "Baseline fixture run",
    "Comparison fixture run",
    "Compare run artifacts",
    "Render fixture reviews",
    "Compare review artifacts",
]

# Each lane's steps after the first one, in order, by stub name.
LANES = [
    ["links", "ruff-format", "ruff-check"],
    ["mypy", "long-functions"],
    ["suite"],
    ["state-store", "smoke", "baseline", "comparison", "compare-run", "render", "compare-review"],
]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=True)


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    target = repo / "scripts" / "check"
    target.write_bytes((REPO_ROOT / "scripts" / "check").read_bytes())
    target.chmod(0o755)
    (repo / "AGENTS.md").write_text("rules\n", encoding="utf-8")
    (repo / "docs" / "operator").mkdir(parents=True)
    (repo / "docs" / "operator" / "topic.md").write_text("one line\n", encoding="utf-8")
    (repo / "docs" / "current-weekly-operator-workflow.md").write_text("index\n", encoding="utf-8")
    (repo / ".gitignore").write_text("/.venv/\n", encoding="utf-8")
    venv_bin = repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    for name in ("python", "autoscout"):
        (venv_bin / name).write_text(STUB_PYTHON, encoding="utf-8")
        (venv_bin / name).chmod(0o755)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@test.test")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "start")
    return repo


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return _make_repo(tmp_path)


def _env(repo: Path, tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("GIT_", "MOCK_"))}
    return {
        **env,
        "MOCK_REPO_ROOT": str(repo),
        "MOCK_STEP_LOG": str(tmp_path / "steps.log"),
        "MOCK_PIDS": str(tmp_path / "pids"),
        **extra,
    }


def _run_gate(repo: Path, tmp_path: Path, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(repo / "scripts" / "check"), *args],
        cwd=repo,
        env=_env(repo, tmp_path, **extra),
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _events(tmp_path: Path) -> list[str]:
    path = tmp_path / "steps.log"
    if not path.exists():
        return []
    return [" ".join(line.split()[:2]) for line in path.read_text(encoding="utf-8").splitlines()]


def _started(tmp_path: Path) -> set[str]:
    return {event.split()[1] for event in _events(tmp_path) if event.startswith("start ")}


def _result_names(stdout: str) -> list[str]:
    names = []
    for line in stdout.splitlines():
        if line.startswith(("[check] ok    ", "[check] FAIL  ")):
            names.append(line[len("[check] ok    ") :].rsplit(None, 1)[0].strip())
    return names


def _recorded_pids(tmp_path: Path) -> list[int]:
    path = tmp_path / "pids"
    if not path.exists():
        return []
    return [int(pid) for pid in path.read_text(encoding="utf-8").split()]


def _alive(pid: int) -> bool:
    """True while *pid* runs; a zombie waiting to be reaped has ended."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return state.stdout.strip() != "" and not state.stdout.strip().startswith("Z")


def _survivors(pids: list[int], within: float = 5.0) -> list[int]:
    deadline = time.monotonic() + within
    while True:
        alive = [pid for pid in pids if _alive(pid)]
        if not alive or time.monotonic() > deadline:
            return alive
        time.sleep(0.02)


def _record(repo: Path) -> str | None:
    path = repo / ".git" / PASS_RECORD
    return path.read_text(encoding="utf-8").strip() if path.exists() else None


def _wait_for_slow_steps(tmp_path: Path, count: int, within: float = 30.0) -> None:
    """Wait until *count* slow steps have started their child process."""
    deadline = time.monotonic() + within
    while len(_recorded_pids(tmp_path)) < 2 * count:
        assert time.monotonic() < deadline, "the slow steps never started"
        time.sleep(0.02)


# ── Two passing runs that several tests read ────────────────────────────────
#
# One run in the main checkout and one, on SQLite, in a worktree of it. In the
# main run the lanes finish in another order than the fixed one: Mypy waits
# for the whole fixtures lane, and the suite for Mypy and then sleeps. The
# Mypy cache's seeding is killed in the main run and fails in the other.

SUITE_SECONDS = 0.8


@dataclass(frozen=True)
class PassingRuns:
    repo: Path
    main: subprocess.CompletedProcess[str]
    main_log: Path
    worktree: Path
    sqlite: subprocess.CompletedProcess[str]
    sqlite_log: Path


@pytest.fixture(scope="module")
def passing(tmp_path_factory: pytest.TempPathFactory) -> PassingRuns:
    base = tmp_path_factory.mktemp("passing")
    repo = _make_repo(base)
    main_log, sqlite_log = base / "main", base / "sqlite"
    main_log.mkdir()
    sqlite_log.mkdir()
    probe = {"MOCK_SIGINT_PROBE": str(main_log / "sigint")} if Path("/proc/self/status").exists() else {}
    main = _run_gate(
        repo,
        main_log,
        MOCK_AFTER="mypy=end:compare-review suite=end:mypy",
        MOCK_SLOW=f"suite={SUITE_SECONDS}",
        MOCK_KILL_SELF="mypy-seed",
        **probe,
    )
    worktree = _add_worktree(repo, base / "worktree")
    sqlite = _run_gate(
        worktree, sqlite_log, "--state-backend", "sqlite", MOCK_REPO_ROOT=str(worktree), MOCK_FAIL="mypy-seed"
    )
    return PassingRuns(repo, main, main_log, worktree, sqlite, sqlite_log)


# ── The fixed order ────────────────────────────────────────────────────────


def test_result_lines_keep_the_fixed_order_when_the_lanes_finish_in_another(passing: PassingRuns) -> None:
    result = passing.main

    assert result.returncode == 0, result.stdout + result.stderr
    assert _result_names(result.stdout) == ORDER_JSON
    events = _events(passing.main_log)
    assert events.index("end compare-review") < events.index("end mypy") < events.index("end suite")
    lines = result.stdout.splitlines()
    suite = next(index for index, line in enumerate(lines) if "Pytest suite (json)" in line)
    sqlite = next(index for index, line in enumerate(lines) if "State Store tests (sqlite)" in line)
    assert lines[suite + 1] == "[check]       summary of suite"
    assert lines[sqlite + 1] == "[check]       summary of state-store"
    assert lines[-1].startswith("[check] PASS: every step completed in ")
    assert _record(passing.repo) is not None


def test_the_sqlite_run_has_no_separate_state_store_step(passing: PassingRuns) -> None:
    result = passing.sqlite

    assert result.returncode == 0, result.stdout + result.stderr
    expected = [name for name in ORDER_JSON if name != "State Store tests (sqlite)"]
    assert _result_names(result.stdout) == [name.replace("(json)", "(sqlite)") for name in expected]
    assert "state-store" not in _started(passing.sqlite_log)


def test_a_steps_time_is_its_own_not_the_time_since_the_gate_started(passing: PassingRuns) -> None:
    # The smoke step's line is printed after the suite, which starts once the smoke step has ended.
    result = passing.main

    assert result.returncode == 0, result.stdout + result.stderr
    smoke = next(line for line in result.stdout.splitlines() if "CLI smoke tests" in line)
    assert float(smoke.split()[-1].rstrip("s")) < SUITE_SECONDS - 0.2


# ── A failing step ─────────────────────────────────────────────────────────
#
# While a step fails, every other lane is in a long step: the failing step
# waits until their child processes run. The stakes lane runs alone, so a
# failure there has no other lane to stop.


@pytest.mark.parametrize(
    ("failing", "name", "slow"),
    [
        ("ruff-check", "Ruff lint", []),
        ("mypy", "Mypy", ["suite", "state-store"]),
        ("suite", "Pytest suite (json)", ["mypy", "state-store"]),
        ("baseline", "Baseline fixture run", ["suite", "mypy"]),
    ],
)
def test_a_failure_in_any_lane_fails_the_gate_with_its_output_stops_the_others_and_records_no_pass(
    repo: Path, tmp_path: Path, failing: str, name: str, slow: list[str]
) -> None:
    after = {"MOCK_AFTER": f"{failing}=" + ",".join(f"child:{step}" for step in slow)} if slow else {}
    started = time.monotonic()
    result = _run_gate(repo, tmp_path, MOCK_FAIL=failing, MOCK_SLOW=" ".join(f"{step}=60" for step in slow), **after)
    elapsed = time.monotonic() - started

    assert result.returncode == 1
    assert elapsed < 20
    assert f"[check] FAIL  {name}" in result.stdout
    assert "[check] ---- full output of the failing step ----" in result.stdout
    assert f"boom from {failing}" in result.stdout
    assert "PASS" not in result.stdout
    # The stakes lane's lines before it, then the failure, and nothing of a lane still running.
    stakes = ORDER_JSON[: len(LANES[0]) + 4]
    assert _result_names(result.stdout) == [
        step for step in stakes if ORDER_JSON.index(step) < ORDER_JSON.index(name)
    ] + [name]
    assert _record(repo) is None
    lane = next(lane for lane in LANES if failing in lane)
    started_steps = _started(tmp_path)
    if lane is LANES[0]:
        # A failure before the lanes starts none of them.
        assert started_steps == set(lane[: lane.index(failing) + 1])
    for step in [failing, *slow]:
        steps = next(lane for lane in LANES if step in lane)
        assert not started_steps & set(steps[steps.index(step) + 1 :])
    pids = _recorded_pids(tmp_path)
    assert len(pids) == 2 * len(slow)
    assert _survivors(pids) == []


# ── Stopped from outside ───────────────────────────────────────────────────


def _start_gate(repo: Path, tmp_path: Path, **popen: object) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [str(repo / "scripts" / "check")],
        cwd=repo,
        env=_env(repo, tmp_path, MOCK_SLOW="suite=60 state-store=60"),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        **popen,  # type: ignore[call-overload]
    )


@pytest.mark.parametrize(("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGINT, 130)])
def test_a_signal_to_the_gate_alone_stops_every_lane(repo: Path, tmp_path: Path, signum: int, code: int) -> None:
    gate = _start_gate(repo, tmp_path)
    _wait_for_slow_steps(tmp_path, 2)

    gate.send_signal(signum)
    gate.communicate(timeout=20)

    assert gate.returncode == code
    assert _survivors(_recorded_pids(tmp_path)) == []
    assert _record(repo) is None


def test_a_lane_whose_controlling_process_is_killed_fails_the_gate_and_stops_the_others(
    repo: Path, tmp_path: Path
) -> None:
    # Long functions is the types lane's last step: once it ends, nothing of that lane runs on.
    started = time.monotonic()
    result = _run_gate(
        repo,
        tmp_path,
        MOCK_SLOW="suite=60 state-store=60",
        MOCK_AFTER="long-functions=child:suite,child:state-store",
        MOCK_KILL_LANE="long-functions",
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 1, result.stdout + result.stderr
    assert elapsed < 20
    assert "[check] FAIL  a lane of the gate ended without reporting its steps" in result.stdout
    assert "PASS" not in result.stdout
    assert _record(repo) is None
    pids = _recorded_pids(tmp_path)
    assert len(pids) == 4
    assert _survivors(pids) == []


def test_a_lane_whose_controlling_process_is_killed_during_a_step_leaves_no_step_running(
    repo: Path, tmp_path: Path
) -> None:
    # The suite step and its child process lose their parent, the lane's inner subshell, with it.
    started = time.monotonic()
    result = _run_gate(
        repo,
        tmp_path,
        MOCK_SLOW="suite=60 state-store=60",
        MOCK_AFTER="suite=child:state-store",
        MOCK_KILL_DURING="suite",
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 1, result.stdout + result.stderr
    assert elapsed < 20
    assert "[check] FAIL  a lane of the gate ended without reporting its steps" in result.stdout
    assert "PASS" not in result.stdout
    assert _record(repo) is None
    pids = _recorded_pids(tmp_path)
    assert len(pids) == 4
    assert _survivors(pids) == []


def test_the_code_gates_kill_of_the_process_group_reaches_every_lane(repo: Path, tmp_path: Path) -> None:
    gate = _start_gate(repo, tmp_path, start_new_session=True)
    _wait_for_slow_steps(tmp_path, 2)

    os.killpg(gate.pid, signal.SIGKILL)
    gate.communicate(timeout=20)

    assert _survivors(_recorded_pids(tmp_path)) == []


# ── One Mypy cache per checkout ─────────────────────────────────────────────


def _mypy_arguments(tmp_path: Path) -> list[str]:
    start = next(line for line in (tmp_path / "steps.log").read_text(encoding="utf-8").splitlines() if " mypy " in line)
    return start.split()


def _mypy_cache_dir(tmp_path: Path) -> str:
    arguments = _mypy_arguments(tmp_path)
    return arguments[arguments.index("--cache-dir") + 1]


def _add_worktree(repo: Path, path: Path) -> Path:
    _git(repo, "worktree", "add", "-q", str(path))
    venv_bin = path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    for name in ("python", "autoscout"):
        (venv_bin / name).write_text(STUB_PYTHON, encoding="utf-8")
        (venv_bin / name).chmod(0o755)
    return path


def test_each_checkout_gives_mypy_its_own_cache_seeded_first_and_its_absolute_path(passing: PassingRuns) -> None:
    repo, main_log, worktree, worktree_log = passing.repo, passing.main_log, passing.worktree, passing.sqlite_log
    assert passing.main.returncode == 0 and passing.sqlite.returncode == 0

    common = (repo / ".git").resolve()
    for log, checkout, cache in [
        (main_log, repo, common / "autoscout-mypy-cache"),
        (worktree_log, worktree, common / "worktrees" / "worktree" / "autoscout-mypy-cache"),
    ]:
        assert _mypy_cache_dir(log) == str(cache)
        assert _mypy_arguments(log)[-1] == f"{checkout}/autoscout"
        events = _events(log)
        assert events.index("start mypy-seed") < events.index("start mypy")
        seeding = next(
            line for line in (log / "steps.log").read_text(encoding="utf-8").splitlines() if "mypy-seed" in line
        )
        assert seeding.split()[-3:] == [str(cache), str(checkout), str(common)]


def test_a_seeding_that_fails_or_is_killed_still_runs_mypy_and_the_gate_passes(passing: PassingRuns) -> None:
    for result, log in [(passing.main, passing.main_log), (passing.sqlite, passing.sqlite_log)]:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "[check] ok    Mypy" in result.stdout
        events = _events(log)
        assert "end mypy-seed" not in events
        assert events.index("start mypy-seed") < events.index("start mypy") < events.index("end mypy")


# run_mypy itself, under errexit, with an interpreter whose seeding writes a
# traceback and then exits non-zero or is killed.
SEEDING_STUB = r"""#!/bin/sh
case "$2" in
  autoscout.mypy_cache)
    echo "Traceback: ModuleNotFoundError: No module named 'librt.internal'" >&2
    [ "$MOCK_SEEDING" = killed ] && kill -KILL $$
    exit 1;;
  mypy) echo "mypy checked $5 with the cache $4"; exit "$MOCK_MYPY_STATUS";;
esac
exit 2
"""


@pytest.mark.parametrize("seeding", ["exits non-zero", "killed"])
@pytest.mark.parametrize("mypy_status", [0, 1])
def test_run_mypy_runs_mypy_after_any_seeding_failure_and_reports_mypys_status(
    tmp_path: Path, seeding: str, mypy_status: int
) -> None:
    interpreter = tmp_path / "python"
    interpreter.write_text(SEEDING_STUB, encoding="utf-8")
    interpreter.chmod(0o755)
    body = f"""
{_gate_function("run_mypy")}
INTERPRETER="{interpreter}"
REPO_ROOT="{tmp_path}/checkout"
MYPY_CACHE_DIR="{tmp_path}/cache"
MYPY_COMMON_DIR="{tmp_path}/common"
export MOCK_SEEDING="{seeding.split()[0]}" MOCK_MYPY_STATUS={mypy_status}
run_mypy
echo "run_mypy passed"
"""
    result = _drive(tmp_path, body)

    assert result.returncode == mypy_status, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert lines[:2] == [
        "Mypy cache not seeded: the seeding command failed",
        f"mypy checked {tmp_path}/checkout/autoscout with the cache {tmp_path}/cache",
    ]
    assert (lines[2:] == ["run_mypy passed"]) == (mypy_status == 0)
    assert "Traceback" not in result.stdout + result.stderr


def test_removing_a_worktree_pruning_and_gc_leave_the_mypy_cache_alone(repo: Path, tmp_path: Path) -> None:
    worktree = _add_worktree(repo, tmp_path / "worktree")
    cache = repo / ".git" / "autoscout-mypy-cache"
    cache.mkdir()
    (cache / "entry.json").write_text("{}\n", encoding="utf-8")

    _git(repo, "worktree", "remove", "--force", str(worktree))
    _git(repo, "worktree", "prune")
    _git(repo, "gc", "--prune=now", "--quiet")

    assert (cache / "entry.json").read_text(encoding="utf-8") == "{}\n"
    assert subprocess.run(["git", "fsck"], cwd=repo, capture_output=True, check=False).returncode == 0


def test_outside_a_git_checkout_mypy_keeps_its_default_cache(repo: Path, tmp_path: Path) -> None:
    subprocess.run(["rm", "-rf", str(repo / ".git")], check=True)

    result = _run_gate(repo, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _mypy_cache_dir(tmp_path) == ".mypy_cache"


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="reads the signal mask from /proc")
def test_the_steps_of_a_lane_get_sigint_with_its_default_action(passing: PassingRuns) -> None:
    """A background command starts with SIGINT ignored; tests that send SIGINT need it back."""
    assert passing.main.returncode == 0, passing.main.stdout + passing.main.stderr
    ignored = int((passing.main_log / "sigint").read_text(encoding="utf-8").split()[1], 16)
    assert not ignored & (1 << (signal.SIGINT - 1))


# ── A lane that ends between two looks of the gate ─────────────────────────
#
# These drive the gate's own functions, taken from scripts/check, in a small
# Bash script, so the files a lane writes can be placed at an exact moment.

GATE_FUNCTIONS = (
    "start_lane",
    "process_tree",
    "parent_of",
    "started_at",
    "claim_lane",
    "lane_inner",
    "stop_lanes",
    "forget_ended_lanes",
    "first_failure",
    "fail_gate",
    "any_failure",
    "lane_lost",
    "report_lanes",
)


def _gate_function(name: str) -> str:
    text = (REPO_ROOT / "scripts" / "check").read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, flags=re.MULTILINE | re.DOTALL)
    assert match, f"scripts/check has no function {name}"
    return match.group()


def _gate_functions() -> str:
    return "".join(_gate_function(name) for name in GATE_FUNCTIONS)


def _harness(tmp_path: Path, body: str) -> list[str]:
    lanes = tmp_path / "lanes"
    lanes.mkdir()
    script = f'set -euo pipefail\nLANE_DIR="{lanes}"\nLANE_PIDS=""\n{_gate_functions()}\n{body}\n'
    return ["bash", "-c", script]


def _drive(tmp_path: Path, body: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(_harness(tmp_path, body), capture_output=True, text=True, check=False, timeout=timeout)


# The real any_failure is kept as real_any_failure. The any_failure the gate
# calls, on its LOOKth call and when the real one finds no failure, runs
# place_late_files: its files appear after that look and before the gate's look
# at the lane's exit file, the window a lane can end in.
LATE_FAILURE = """
eval "$(declare -f any_failure | sed '1s/any_failure/real_any_failure/')"
calls=0
any_failure() {
    calls=$((calls + 1))
    if real_any_failure; then
        return 0
    fi
    if ((calls == LOOK)); then
        place_late_files
    fi
    return 1
}
report_lanes a b
echo "the gate went on to record a pass"
"""

# Lane a passed its one step, lane b its first. The gate looks once for a
# failure while it waits on lane a (look 1), then once on lane b (look 2).
LAST_LANE_FAILS = """
printf '[check] ok    a1\\n' >"${LANE_DIR}/a-1.ok"
echo 0 >"${LANE_DIR}/a.exit"
printf '[check] ok    b1\\n' >"${LANE_DIR}/b-1.ok"
place_late_files() {
    printf '[check] FAIL  b2\\nboom\\n' >"${LANE_DIR}/b-2.fail"
    echo 1 >"${LANE_DIR}/b.exit"
}
"""

# Lane b has passed and ended; lane a fails its first step while the gate
# waits on it (look 1).
EARLIER_LANE_FAILS = """
printf '[check] ok    b1\\n' >"${LANE_DIR}/b-1.ok"
echo 0 >"${LANE_DIR}/b.exit"
place_late_files() {
    printf '[check] FAIL  a1\\nboom\\n' >"${LANE_DIR}/a-1.fail"
    echo 1 >"${LANE_DIR}/a.exit"
}
"""


@pytest.mark.parametrize(
    ("setup", "look", "failing"),
    [(LAST_LANE_FAILS, 2, "b2"), (EARLIER_LANE_FAILS, 1, "a1")],
    ids=["the last lane", "an earlier lane"],
)
def test_a_lane_that_fails_between_the_gates_two_looks_fails_the_gate(
    tmp_path: Path, setup: str, look: int, failing: str
) -> None:
    result = _drive(tmp_path, setup + LATE_FAILURE.replace("LOOK", str(look)))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "the gate went on to record a pass" not in result.stdout
    assert f"[check] FAIL  {failing}" in result.stdout


def test_a_lane_that_ends_without_reporting_between_the_gates_two_looks_fails_the_gate(tmp_path: Path) -> None:
    # Killed from outside: no report, an exit status that is not 0.
    setup = LAST_LANE_FAILS.replace("""    printf '[check] FAIL  b2\\nboom\\n' >"${LANE_DIR}/b-2.fail"\n""", "")

    result = _drive(tmp_path, setup + LATE_FAILURE.replace("LOOK", "2"))

    assert result.returncode == 1, result.stdout + result.stderr
    assert "[check] FAIL  a lane of the gate ended without reporting its steps" in result.stdout


def test_a_lane_that_ends_well_is_never_read_as_failed_while_its_exit_status_is_written(tmp_path: Path) -> None:
    # Bash runs a function before a builtin of the same name, so this echo and
    # printf run after their redirection has opened the file, before they write
    # it: each asks the gate's any_failure what it would see at that moment.
    body = """
seen="${LANE_DIR}/../seen"
echo() { real_any_failure_at_write; builtin echo "$@"; }
printf() { real_any_failure_at_write; builtin printf "$@"; }
real_any_failure_at_write() {
    if any_failure; then builtin echo failure >>"${seen}"; else builtin echo none >>"${seen}"; fi
}
passing_steps() { :; }
start_lane a passing_steps
wait
builtin echo "exit status: $(cat "${LANE_DIR}/a.exit")"
"""
    result = _drive(tmp_path, body)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "exit status: 0" in result.stdout
    seen = (tmp_path / "seen").read_text(encoding="utf-8").split()
    assert seen and set(seen) == {"none"}


# The lane's controlling process renames <lane>.exit.part to <lane>.exit with
# mv; this mv stands in for it at that moment, after the steps have ended.
@pytest.mark.parametrize(
    "mv",
    ['mv() { kill -KILL "${BASHPID}"; }', "mv() { return 1; }"],
    ids=["killed before it writes its status", "cannot write its status"],
)
def test_a_lane_that_ends_without_writing_its_exit_status_fails_the_gate_instead_of_hanging(
    tmp_path: Path, mv: str
) -> None:
    body = f"""
{mv}
passing_steps() {{ printf '[check] ok    a1\\n' >"${{LANE_DIR}}/a-1.ok"; }}
start_lane a passing_steps
report_lanes a
echo "the gate went on to record a pass"
"""
    result = _drive(tmp_path, body, timeout=15)

    assert result.returncode == 1, result.stdout + result.stderr
    assert not (tmp_path / "lanes" / "a.exit").exists()
    assert "[check] ok    a1" in result.stdout
    assert "[check] FAIL  a lane of the gate ended without reporting its steps" in result.stdout
    assert "the gate went on to record a pass" not in result.stdout


# ── A lane's id the system has given to another process ────────────────────
#
# Lane a ends first; Bash reaps it, and the system may give its id to an
# unrelated process. The harness puts the id of such a process (started here,
# so it is no child of the gate) in place of lane a's. Lane b is reported
# first, so the gate has not reached lane a when lane b fails or the gate is
# stopped.

LANE_A_ENDS = """
passing_steps() { :; }
start_lane a passing_steps
while [[ ! -f "${LANE_DIR}/a.exit" ]]; do sleep 0.05; done
wait
LANE_PIDS=" a:UNRELATED"
"""

# Killed before it wrote its exit file, as SIGKILL from outside would. The
# steps run in the inner subshell; its parent is the lane's controlling
# process. (BASHPID is read outside the command substitution, which is a
# subshell of its own.)
LANE_A_IS_KILLED = """
killed_steps() { local inner="${BASHPID}"; kill -KILL "$(parent_of "${inner}")"; }
start_lane a killed_steps
wait || true
[[ ! -f "${LANE_DIR}/a.exit" ]] || { echo "lane a wrote its exit file"; exit 3; }
LANE_PIDS=" a:UNRELATED"
"""

LANE_B_FAILS = """
failing_steps() { printf '[check] FAIL  b1\\nboom\\n' >"${LANE_DIR}/b-1.fail"; exit 1; }
start_lane b failing_steps
while [[ ! -f "${LANE_DIR}/b.exit" ]]; do sleep 0.05; done
report_lanes b a
"""


def _unrelated_process() -> subprocess.Popen[bytes]:
    return subprocess.Popen(["sleep", "60"])


@pytest.mark.parametrize("lane_a", [LANE_A_ENDS, LANE_A_IS_KILLED], ids=["ended", "killed"])
def test_a_failure_never_signals_a_process_that_took_an_ended_lanes_id(tmp_path: Path, lane_a: str) -> None:
    unrelated = _unrelated_process()
    try:
        result = _drive(tmp_path, lane_a.replace("UNRELATED", str(unrelated.pid)) + LANE_B_FAILS, timeout=30)

        assert result.returncode == 1, result.stdout + result.stderr
        assert "[check] FAIL  b1" in result.stdout
        assert _alive(unrelated.pid)
    finally:
        unrelated.kill()
        unrelated.wait()


def test_a_signal_to_the_gate_never_signals_a_process_that_took_an_ended_lanes_id(tmp_path: Path) -> None:
    unrelated = _unrelated_process()
    ready = tmp_path / "ready"
    body = (
        LANE_A_ENDS.replace("UNRELATED", str(unrelated.pid))
        + f"""
trap 'stop_lanes || true' EXIT
trap 'exit 143' TERM
long_steps() {{ sleep 30 & echo $! >"{tmp_path}/b-child"; wait; }}
start_lane b long_steps
while [[ ! -f "{tmp_path}/b-child" ]]; do sleep 0.05; done
touch "{ready}"
report_lanes b a
"""
    )
    try:
        gate = subprocess.Popen(_harness(tmp_path, body), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.monotonic() + 30
        while not ready.exists():
            assert time.monotonic() < deadline and gate.poll() is None, "the harness never got ready"
            time.sleep(0.05)

        gate.send_signal(signal.SIGTERM)
        gate.communicate(timeout=20)

        assert gate.returncode == 143
        assert _alive(unrelated.pid)
        assert _survivors([int((tmp_path / "b-child").read_text(encoding="utf-8"))]) == []
    finally:
        unrelated.kill()
        unrelated.wait()


# ── The suite's worker count ───────────────────────────────────────────────
#
# suite_workers, taken from scripts/check, with cpu_counts replaced by one
# that prints the counts of the machine under test ("<cores> <threads>").


def _suite_workers(counts: str | None, **env: str) -> str:
    fake = "cpu_counts() { return 1; }" if counts is None else f"cpu_counts() {{ echo '{counts}'; }}"
    script = f"set -euo pipefail\n{_gate_function('suite_workers')}\n{fake}\nsuite_workers\n"
    base = {key: value for key, value in os.environ.items() if key != "PYTEST_XDIST_AUTO_NUM_WORKERS"}
    result = subprocess.run(
        ["bash", "-c", script], env={**base, **env}, capture_output=True, text=True, check=True, timeout=10
    )
    return result.stdout.strip()


def test_a_machine_with_two_threads_a_core_runs_the_suite_on_its_cores_and_half_again() -> None:
    assert _suite_workers("4 8") == "6"


def test_a_machine_whose_threads_are_its_cores_keeps_pytest_xdists_own_count() -> None:
    assert _suite_workers("8 8") == "auto"


@pytest.mark.parametrize("counts", [None, "", "4", "four eight", "0 8"])
def test_counts_that_cannot_be_read_keep_pytest_xdists_own_count(counts: str | None) -> None:
    assert _suite_workers(counts) == "auto"


def test_the_operators_own_worker_count_wins() -> None:
    # pytest-xdist reads the variable for "-n auto", so the gate passes "auto" on.
    assert _suite_workers("4 8", PYTEST_XDIST_AUTO_NUM_WORKERS="3") == "auto"


def test_the_gate_runs_the_suite_on_the_count_suite_workers_gives_this_machine(passing: PassingRuns) -> None:
    script = f"set -euo pipefail\n{_gate_function('cpu_counts')}\n{_gate_function('suite_workers')}\nsuite_workers\n"
    expected = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True, timeout=10).stdout
    suite = next(
        line.split()
        for line in (passing.main_log / "steps.log").read_text(encoding="utf-8").splitlines()
        if line.startswith("start suite ")
    )

    assert suite[suite.index("-n") + 1] == expected.strip()

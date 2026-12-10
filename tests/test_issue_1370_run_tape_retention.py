"""Issue #1370: Run Tape retention, the separate starts of a night, and which start published.

The retention and the listing are tested through the tape module's interface
(a recorder records a start, prunes, and the listing reads the nights back);
the weekly run through its entry with the fixture night of #1362.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from datetime import UTC
from datetime import date
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from autoscout.config import validate_config
from autoscout.git_envelope import LOG_RESIDUE_DIR
from autoscout.git_envelope import PROGRESS_SNAPSHOT_FILE
from autoscout.git_envelope import GitRepositoryAdapter
from autoscout.run_tape import BYTES_PER_GIGABYTE
from autoscout.run_tape import DEFAULT_KEEP_GIGABYTES
from autoscout.run_tape import DEFAULT_KEEP_NIGHTS
from autoscout.run_tape import REASON_PRUNE_LIST_FAILED
from autoscout.run_tape import REASON_PRUNE_REMOVE_FAILED
from autoscout.run_tape import REASON_RETENTION_INVALID
from autoscout.run_tape import RUN_TAPE_STAGE
from autoscout.run_tape import START_FIRST
from autoscout.run_tape import START_RESTART_ON_UPDATED_CODE
from autoscout.run_tape import START_SECOND_ATTEMPT
from autoscout.run_tape import STATUS_DEFAULT_LIMITS
from autoscout.run_tape import STATUS_PRUNE_FAILED
from autoscout.run_tape import STATUS_PRUNED
from autoscout.run_tape import TAPE_DIRECTORY
from autoscout.run_tape import RetentionLimits
from autoscout.run_tape import RunTapeRecorder
from autoscout.run_tape import list_taped_nights
from autoscout.run_tape import prune_taped_nights
from autoscout.run_tape import recording_requested
from autoscout.run_tape import retention_limits
from autoscout.weekly_workflow import RESTARTED_ENV
from autoscout.weekly_workflow import WeeklyWorkflowResult
from autoscout.weekly_workflow import _FixedClockAdapter
from autoscout.weekly_workflow import deterministic_adapters
from autoscout.weekly_workflow import run_weekly_workflow
from tests.run_tape_support import needs_vcr
from tests.test_issue_1362_run_tape import _differing
from tests.test_issue_1362_run_tape import _fixture_config
from tests.test_issue_1362_run_tape import _fixture_night
from tests.test_issue_1362_run_tape import _ModelExtraction
from tests.test_issue_1362_run_tape import _run_artifacts
from tests.test_issue_1362_run_tape import _shelf_size
from tests.test_issue_1362_run_tape import _stage_zero_probe

# The date the fixture night runs on (the deterministic adapters' clock).
FIXTURE_NIGHT = _FixedClockAdapter().today().isoformat()
UNLIMITED_BYTES = 10**15


def _start(
    shelf: Path,
    night: str,
    kind: str = START_FIRST,
    *,
    finish: bool = True,
    limits: RetentionLimits | None = None,
) -> RunTapeRecorder:
    """Record one start of *night* with one model call; finished unless *finish* is false."""
    started = datetime.combine(date.fromisoformat(night), datetime.min.time(), UTC) + timedelta(hours=1)
    previous = list_taped_nights(shelf)
    same_night = sum(len(found.starts) for found in previous if found.night == night)
    recorder = RunTapeRecorder(
        shelf,
        start={"kind": kind},
        facts=dict,
        initial_stage="codex",
        now=lambda: started + timedelta(minutes=same_night),
        retention=limits,
    )
    recorder.note_operation(f"operation-{night}", night)
    recorder.enter_stage("codex")
    recorder.save_model_call(
        {"model": "a-model", "prompt": f"Extract the books of {night} {kind}. " + "x" * 400},
        {"status": "answered", "payload": {"entries": []}},
        purpose="extraction",
        sent_at=started,
        seconds=1.0,
    )
    if finish:
        recorder.close(complete=True)
    assert recorder.drain_problems() == []
    return recorder


def _nights(shelf: Path) -> list[str]:
    return [night.night for night in list_taped_nights(shelf)]


def _days(first: str, count: int) -> list[str]:
    start = date.fromisoformat(first)
    return [(start + timedelta(days=offset)).isoformat() for offset in range(count)]


# -- Retention, through the recorder ----------------------------------------------------


def test_retention_removes_the_oldest_nights_beyond_the_number_to_keep(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    for night in _days("2026-11-01", 5):
        _start(shelf, night)
    current = _start(shelf, "2026-11-06", finish=False, limits=RetentionLimits(nights=3, total_bytes=UNLIMITED_BYTES))

    report = current.prune()

    assert report is not None and report.failure is None
    assert report.removed_nights == ("2026-11-01", "2026-11-02", "2026-11-03")
    assert _nights(shelf) == ["2026-11-04", "2026-11-05", "2026-11-06"]


def test_retention_removes_the_oldest_nights_beyond_the_total_size(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    for night in _days("2026-11-01", 3):
        _start(shelf, night)
    current = _start(shelf, "2026-11-04", finish=False)
    limit = _shelf_size(shelf) - 1

    report = prune_taped_nights(
        shelf, RetentionLimits(nights=60, total_bytes=limit), current_night="2026-11-04", current_tape=current.directory
    )

    assert report.failure is None
    assert report.removed_nights == ("2026-11-01",)
    assert _nights(shelf) == ["2026-11-02", "2026-11-03", "2026-11-04"]
    assert _shelf_size(shelf) <= limit


@pytest.mark.parametrize("limits", [RetentionLimits(nights=1, total_bytes=1), RetentionLimits(nights=1)])
def test_the_night_being_recorded_is_never_removed_whatever_the_limits(tmp_path: Path, limits: RetentionLimits) -> None:
    shelf = tmp_path / "shelf"
    # The night being recorded is older than the others, and an earlier start of it died.
    _start(shelf, "2026-11-01", finish=False)
    current = _start(shelf, "2026-11-01", START_SECOND_ATTEMPT, finish=False, limits=limits)
    for night in _days("2026-11-02", 2):
        _start(shelf, night)

    report = current.prune()

    assert report is not None and report.failure is None
    assert report.removed_nights == ("2026-11-02", "2026-11-03")
    (kept,) = list_taped_nights(shelf)
    assert (kept.night, [start.kind for start in kept.starts]) == ("2026-11-01", [START_FIRST, START_SECOND_ATTEMPT])


def test_the_starts_of_one_night_count_as_one_night_and_go_together(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    for kind in (START_FIRST, START_RESTART_ON_UPDATED_CODE, START_SECOND_ATTEMPT):
        _start(shelf, "2026-11-01", kind)
    _start(shelf, "2026-11-02")

    three = _start(shelf, "2026-11-03", finish=False, limits=RetentionLimits(nights=3, total_bytes=UNLIMITED_BYTES))
    assert three.prune() is not None
    assert [len(night.starts) for night in list_taped_nights(shelf)] == [3, 1, 1]

    two = _start(shelf, "2026-11-03", START_SECOND_ATTEMPT, finish=False, limits=RetentionLimits(nights=2))
    report = two.prune()

    assert report is not None and report.removed_nights == ("2026-11-01",)
    assert [(night.night, len(night.starts)) for night in list_taped_nights(shelf)] == [
        ("2026-11-02", 1),
        ("2026-11-03", 2),
    ]


def test_what_is_not_a_tape_is_left_alone_and_an_unfinished_old_tape_is_pruned(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    _start(shelf, "2026-11-01", finish=False)  # a start of an older night that died
    _start(shelf, "2026-11-02")
    outside = tmp_path / "outside"
    _start(outside, "2026-10-01")
    (outside_tape,) = list_taped_nights(outside)
    strangers = {
        "notes": "a directory of the operator's",
        "2026-10-02_20261002T010000000000Z_first": "a tape's name without a manifest",
        "2026-10-03_20261003T010000000000Z_first": "a tape's name with a manifest that is not JSON",
        "2026-10-04_copy": "a name that is not a tape's",
    }
    for name, text in strangers.items():
        (shelf / name).mkdir()
        (shelf / name / ("manifest.json" if "not JSON" in text else "readme.txt")).write_text(text, encoding="utf-8")
    (shelf / "loose-file.txt").write_text("a file", encoding="utf-8")
    (shelf / outside_tape.starts[0].directory.name.replace("2026-10-01", "2026-10-05")).symlink_to(
        outside_tape.starts[0].directory
    )
    current = _start(shelf, "2026-11-03", finish=False, limits=RetentionLimits(nights=1, total_bytes=1))

    report = current.prune()

    assert report is not None and report.failure is None
    assert report.removed_nights == ("2026-11-01", "2026-11-02")
    assert _nights(shelf) == ["2026-11-03"]
    for name in strangers:
        assert (shelf / name).is_dir()
    assert (shelf / "loose-file.txt").is_file()
    assert _nights(outside) == ["2026-10-01"]


@pytest.mark.skipif(os.geteuid() == 0, reason="permissions do not bind root")
@pytest.mark.parametrize("failure", [REASON_PRUNE_LIST_FAILED, REASON_PRUNE_REMOVE_FAILED])
def test_a_pruning_failure_is_named_and_never_raises(tmp_path: Path, failure: str) -> None:
    shelf = tmp_path / "shelf"
    old = _start(shelf, "2026-11-01")
    current = _start(shelf, "2026-11-02", finish=False, limits=RetentionLimits(nights=1))
    locked = shelf if failure == REASON_PRUNE_LIST_FAILED else old.directory
    assert locked is not None
    mode = locked.stat().st_mode
    locked.chmod(0o300 if failure == REASON_PRUNE_LIST_FAILED else 0o500)
    try:
        report = current.prune()
    finally:
        locked.chmod(mode)

    assert report is not None
    assert (report.failure, report.removed_nights) == (failure, ())
    assert _nights(shelf) == ["2026-11-01", "2026-11-02"]


def test_a_start_that_records_no_tape_does_not_prune(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    _start(shelf, "2026-11-01")
    unopened = RunTapeRecorder(shelf, start={}, facts=dict, initial_stage="", retention=RetentionLimits(nights=1))
    unopened.note_operation("operation", "2026-11-02")

    assert unopened.prune() is None
    assert RunTapeRecorder.refused(REASON_RETENTION_INVALID).prune() is None
    assert _nights(shelf) == ["2026-11-01"]


# -- The config ------------------------------------------------------------------------


def _config_errors(run_tape: Any) -> list[str]:
    return [error for error in validate_config({"sources": [], "run_tape": run_tape}) if "run_tape" in error]


def test_the_limits_default_to_sixty_nights_and_the_stated_size() -> None:
    assert DEFAULT_KEEP_NIGHTS == 60
    for config in ({}, {"run_tape": {"record": True}}, {"run_tape": True}):
        assert retention_limits(config) == (RetentionLimits(60, DEFAULT_KEEP_GIGABYTES * BYTES_PER_GIGABYTE), [])


def test_the_limits_are_read_from_the_weekly_config() -> None:
    config = {"run_tape": {"record": True, "keep_nights": 14, "keep_gigabytes": 0.5}}

    assert retention_limits(config) == (RetentionLimits(14, BYTES_PER_GIGABYTE // 2), [])
    assert _config_errors(config["run_tape"]) == []


@pytest.mark.parametrize(
    "run_tape",
    [
        {"record": True, "keep_nights": 0},
        {"record": True, "keep_nights": "60"},
        {"record": True, "keep_nights": True},
        {"record": True, "keep_nights": 1.5},
        {"record": True, "keep_gigabytes": 0},
        {"record": True, "keep_gigabytes": -1},
        {"record": True, "keep_gigabytes": "20"},
        {"record": True, "keep_gigabytes": math.inf},
    ],
)
def test_an_unusable_limit_is_reported_and_its_default_applies_without_untaping_the_night(run_tape: Any) -> None:
    limits, errors = retention_limits({"run_tape": run_tape})

    assert len(errors) == 1
    assert len(_config_errors(run_tape)) == 1
    assert limits == RetentionLimits()
    assert recording_requested({"run_tape": run_tape}) is True


def test_an_unusable_limit_keeps_the_other_usable_one() -> None:
    limits, errors = retention_limits({"run_tape": {"keep_nights": 7, "keep_gigabytes": "lots"}})

    assert (limits.nights, len(errors)) == (7, 1)


# -- The weekly run --------------------------------------------------------------------


@pytest.fixture(scope="module")
def untaped_night(tmp_path_factory: pytest.TempPathFactory) -> tuple[WeeklyWorkflowResult, dict[str, bytes]]:
    result, output_dir = _fixture_night(tmp_path_factory.mktemp("night") / "untaped")
    return result, _run_artifacts(output_dir)


def _shelf(root: Path) -> Path:
    return root / "repository" / TAPE_DIRECTORY


def _seed(shelf: Path, nights: list[str]) -> None:
    for night in nights:
        _start(shelf, night)


def _tape_entries(result: WeeklyWorkflowResult) -> list[dict[str, Any]]:
    return [entry for entry in result.log if entry.get("stage") == RUN_TAPE_STAGE]


@needs_vcr
def test_a_night_that_records_prunes_the_oldest_nights_before_its_commit(tmp_path: Path) -> None:
    _seed(_shelf(tmp_path), ["1999-12-29", "1999-12-30", "1999-12-31"])

    result, _output_dir = _fixture_night(tmp_path, {"record": True, "keep_nights": 2})

    assert result.outcome.value.startswith("completed/"), result.failed_stage
    (entry,) = _tape_entries(result)
    assert entry["status"] == STATUS_PRUNED
    assert entry["detail"]["removed_nights"] == ["1999-12-29", "1999-12-30"]
    assert _nights(_shelf(tmp_path)) == ["1999-12-31", FIXTURE_NIGHT]
    # The pruning comes before the repository's commit.
    stages = [logged["stage"] for logged in result.log]
    assert stages.index(RUN_TAPE_STAGE) < stages.index("repository-finalize")


def test_a_night_that_does_not_record_does_not_prune(tmp_path: Path) -> None:
    _seed(_shelf(tmp_path), ["1999-12-30", "1999-12-31"])

    result, _output_dir = _fixture_night(tmp_path, {"record": False, "keep_nights": 1})

    assert _tape_entries(result) == []
    assert _nights(_shelf(tmp_path)) == ["1999-12-30", "1999-12-31"]


@needs_vcr
def test_an_unusable_limit_leaves_the_night_running_on_the_defaults_with_the_reason_logged(
    tmp_path: Path, untaped_night: tuple[WeeklyWorkflowResult, dict[str, bytes]]
) -> None:
    untaped, _artifacts = untaped_night
    old = _days("1999-10-01", DEFAULT_KEEP_NIGHTS)
    _seed(_shelf(tmp_path), old)

    result, _output_dir = _fixture_night(tmp_path, {"record": True, "keep_nights": "all of them"})

    assert result.outcome == untaped.outcome
    assert [(entry["status"], entry.get("reason_code")) for entry in _tape_entries(result)] == [
        (STATUS_DEFAULT_LIMITS, REASON_RETENTION_INVALID),
        (STATUS_PRUNED, None),
    ]
    # Sixty nights are kept: the fixture night and the fifty-nine newest before it.
    assert _nights(_shelf(tmp_path)) == [*old[1:], FIXTURE_NIGHT]


@needs_vcr
@pytest.mark.skipif(os.geteuid() == 0, reason="permissions do not bind root")
def test_a_pruning_failure_leaves_the_same_run_result_and_a_reason_in_the_log(
    tmp_path: Path, untaped_night: tuple[WeeklyWorkflowResult, dict[str, bytes]]
) -> None:
    untaped, untaped_artifacts = untaped_night
    old = _start(_shelf(tmp_path), "1999-12-31")
    assert old.directory is not None
    old.directory.chmod(0o500)
    try:
        result, output_dir = _fixture_night(tmp_path, {"record": True, "keep_nights": 1})
    finally:
        old.directory.chmod(0o700)

    assert result.outcome == untaped.outcome
    assert _differing(untaped_artifacts, _run_artifacts(output_dir)) == []
    assert [(entry["status"], entry["reason_code"]) for entry in _tape_entries(result)] == [
        (STATUS_PRUNE_FAILED, REASON_PRUNE_REMOVE_FAILED)
    ]
    assert _nights(_shelf(tmp_path)) == ["1999-12-31", FIXTURE_NIGHT]


# -- Which start of a night published ----------------------------------------------------


class _Killed(BaseException):
    """The process dying: no ``except Exception`` of the workflow catches it."""


class _DyingExtraction(_ModelExtraction):
    def fulfill(self, output_dir: Path, **kwargs: Any) -> dict[str, Any]:
        raise _Killed


class _PublishingRepository:
    """A repository adapter whose every finalization makes and pushes a new commit."""

    def __init__(self) -> None:
        self.commits: list[str] = []

    def preflight(self, validated_artifact_allowlist: set[Path] | None = None) -> dict[str, Any]:
        return {"status": "ok"}

    def update(self, validated_artifact_allowlist: set[Path] | None = None) -> dict[str, Any]:
        return {"status": "ok", "pulled": False}

    def finalize(self, output_dir: Path) -> dict[str, Any]:
        self.commits.append(f"{len(self.commits) + 1:040x}")
        return {"status": "ok", "committed": True, "pushed": True, "commit_hash": self.commits[-1]}

    def release_guard(self) -> None:
        pass


@needs_vcr
def test_each_start_of_a_night_has_its_own_tape_and_the_listing_names_the_one_that_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _fixture_config(tmp_path, {"record": True})
    output_dir = tmp_path / "run"
    repository = _PublishingRepository()

    def start(extraction: _ModelExtraction, **kwargs: Any) -> WeeklyWorkflowResult:
        adapters = deterministic_adapters()
        adapters.codex = extraction
        adapters.stage_zero_codex_probe = _stage_zero_probe(tmp_path / "stage-zero")
        adapters.run_tape_root = tmp_path / "repository"
        adapters.repository = repository
        return run_weekly_workflow(config, output_dir, adapters=adapters, **kwargs)

    monkeypatch.delenv(RESTARTED_ENV, raising=False)
    with pytest.raises(_Killed):
        start(_DyingExtraction())
    monkeypatch.setenv(RESTARTED_ENV, "1")
    with pytest.raises(_Killed):
        start(_DyingExtraction())
    monkeypatch.delenv(RESTARTED_ENV)
    published = start(_ModelExtraction(), scheduled=True, second_attempt=True)

    assert published.outcome.value.startswith("completed/"), published.failed_stage
    (night,) = list_taped_nights(_shelf(tmp_path))
    assert night.night == FIXTURE_NIGHT
    assert [(start.kind, start.complete, start.published) for start in night.starts] == [
        (START_FIRST, False, False),
        (START_RESTART_ON_UPDATED_CODE, False, False),
        (START_SECOND_ATTEMPT, True, True),
    ]
    assert len({start.directory for start in night.starts}) == 3
    assert night.published_start == night.starts[-1]
    # The published commit is the last one the run's finalization made: the one that published its log.
    assert night.published_start.published_commit == repository.commits[-1]
    assert night.published_start.outcome == published.outcome.value


# -- The run's commit on a real repository -----------------------------------------------


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@needs_vcr
@pytest.mark.skipif(os.geteuid() == 0, reason="permissions do not bind root")
def test_a_pruning_failure_leaves_the_tracked_tree_unmodified_after_the_runs_commit(tmp_path: Path) -> None:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    repo.mkdir()
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@test.test")
    _git(repo, "config", "user.name", "Test")
    ignored = [TAPE_DIRECTORY, LOG_RESIDUE_DIR, Path("stage-zero"), Path("extraction-work")]
    (repo / ".gitignore").write_text("".join(f"/{path.as_posix()}/\n" for path in ignored), encoding="utf-8")
    config = _fixture_config(repo, {"record": True, "keep_nights": 1})
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "--set-upstream", "origin", "main")
    old = _start(repo / TAPE_DIRECTORY, "1999-12-31")
    assert old.directory is not None
    adapters = deterministic_adapters()
    adapters.codex = _ModelExtraction()
    adapters.stage_zero_codex_probe = _stage_zero_probe(repo / "stage-zero")
    adapters.run_tape_root = repo
    adapters.repository = GitRepositoryAdapter(repo, expected_branch="main")

    old.directory.chmod(0o500)
    try:
        result = run_weekly_workflow(config, repo / "run", adapters=adapters)
    finally:
        old.directory.chmod(0o700)

    assert result.outcome.value.startswith("completed/"), (result.failed_stage, result.log[-3:])
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    assert [line for line in status.splitlines() if Path(line[3:]).name != PROGRESS_SNAPSHOT_FILE] == []
    head = _git(repo, "rev-parse", "HEAD")
    assert head == _git(repo, "rev-parse", "origin/main")
    committed = json.loads(_git(repo, "show", "HEAD:run/workflow-log.json"))
    assert [(entry["status"], entry.get("reason_code")) for entry in committed if entry["stage"] == RUN_TAPE_STAGE] == [
        (STATUS_PRUNE_FAILED, REASON_PRUNE_REMOVE_FAILED)
    ]
    nights = list_taped_nights(repo / TAPE_DIRECTORY)
    assert [night.night for night in nights] == ["1999-12-31", FIXTURE_NIGHT]
    published = nights[-1].published_start
    assert published is not None and published.published_commit == head

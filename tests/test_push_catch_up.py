"""Finalize replays the run's commit when the remote moved during the run (a merge in the day)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from autoscout.git_envelope import PUSH_REJECTED_CHECKOUT_NOT_CLEAN
from autoscout.git_envelope import PUSH_REJECTED_REMOTE_CHANGED_STATE
from autoscout.git_envelope import GitRepositoryAdapter

RUN_DIR = Path("runs") / "current-weekly"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True).stdout.strip()


def _commit(repo: Path, rel: str, text: str, message: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-m", message)


def _identity(repo: Path) -> None:
    _git(repo, "config", "user.email", "test@test.test")
    _git(repo, "config", "user.name", "Test")


@pytest.fixture
def server(tmp_path: Path) -> tuple[Path, Path]:
    """A run checkout and a second clone standing for GitHub merges, sharing a bare remote."""
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", str(remote), str(checkout))
    _identity(checkout)
    _commit(checkout, "code.py", "v1\n", "initial")
    _commit(checkout, str(RUN_DIR / "workflow-log.json"), "{}\n", "state")
    _git(checkout, "push", "origin", "main")
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(remote), str(other))
    _identity(other)
    return checkout, other


def _merge_on_remote(other: Path, rel: str, text: str) -> str:
    _commit(other, rel, text, f"merge {rel}")
    _git(other, "push", "origin", "main")
    return _git(other, "rev-parse", "HEAD")


def _run_writes(checkout: Path) -> Path:
    (checkout / RUN_DIR / "workflow-log.json").write_text('{"night": 1}\n', encoding="utf-8")
    return checkout / RUN_DIR


def test_code_merged_during_the_run_is_caught_up_and_pushed(server):
    checkout, other = server
    merged = _merge_on_remote(other, "feature.py", "new\n")
    output_dir = _run_writes(checkout)

    result = GitRepositoryAdapter(checkout).finalize(output_dir)

    assert result["status"] == "ok"
    assert result["pushed"] is True
    assert result["caught_up"] == 1
    head = _git(checkout, "rev-parse", "HEAD")
    assert result["commit_hash"] == head
    assert _git(checkout, "rev-parse", "HEAD~1") == merged
    assert _git(checkout, "rev-parse", "origin/main") == head
    assert (checkout / "feature.py").read_text(encoding="utf-8") == "new\n"
    assert _git(checkout, "status", "--porcelain", "--untracked-files=no") == ""


def test_remote_change_to_run_state_is_not_replayed(server):
    checkout, other = server
    _merge_on_remote(other, str(RUN_DIR / "decisions.json"), "[]\n")
    output_dir = _run_writes(checkout)

    result = GitRepositoryAdapter(checkout).finalize(output_dir)

    before = _git(checkout, "rev-parse", "HEAD")
    assert result["status"] == "push_failed"
    assert result["committed"] is True
    assert result["reason"] == PUSH_REJECTED_REMOTE_CHANGED_STATE
    assert "decisions.json" in result["detail"]
    assert result["commit_hash"] == before
    # The run's own commit stays on the old base, untouched.
    assert _git(checkout, "rev-list", "--count", "HEAD..origin/main") == "1"


def test_remote_change_to_a_state_file_outside_the_run_dir_is_not_replayed(server):
    checkout, other = server
    _merge_on_remote(other, "data/candidate-visibility.json", "{}\n")
    output_dir = _run_writes(checkout)

    result = GitRepositoryAdapter(checkout).finalize(output_dir)

    assert result["status"] == "push_failed"
    assert result["reason"] == PUSH_REJECTED_REMOTE_CHANGED_STATE


def test_a_checkout_with_other_tracked_changes_is_not_replayed(server):
    checkout, other = server
    _merge_on_remote(other, "feature.py", "new\n")
    output_dir = _run_writes(checkout)
    adapter = GitRepositoryAdapter(checkout)
    # Changed after finalize's own checks, as a stray edit during the push would be.
    real_push = adapter._catch_up_and_push

    def edit_then_catch_up(*args):
        (checkout / "code.py").write_text("edited\n", encoding="utf-8")
        return real_push(*args)

    adapter._catch_up_and_push = edit_then_catch_up
    result = adapter.finalize(output_dir)

    assert result["status"] == "push_failed"
    assert result["reason"] == PUSH_REJECTED_CHECKOUT_NOT_CLEAN
    assert (checkout / "code.py").read_text(encoding="utf-8") == "edited\n"


def test_a_rejection_that_is_not_about_new_remote_commits_is_reported_as_before(server, tmp_path):
    checkout, _ = server
    output_dir = _run_writes(checkout)
    # Point the push at a remote that refuses every update.
    hook = tmp_path / "remote.git" / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho refused-by-hook >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)

    result = GitRepositoryAdapter(checkout).finalize(output_dir)

    assert result["status"] == "push_failed"
    assert "refused-by-hook" in result["reason"]
    assert _git(checkout, "rev-list", "--count", "HEAD..origin/main") == "0"

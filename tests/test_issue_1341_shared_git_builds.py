"""A Git repository shared through ``built_once`` starts no background work (#1341).

Tests copy the shared build while it may still be written to; a detached
``git maintenance run --auto`` left behind by the build's last commit or push
once removed its lock file in the middle of a test's copy.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.built_once import built_once
from tests.built_once import copy_of_built
from tests.built_once import without_background_git_maintenance


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, env=env)


def _checkout_with_bare_remote(directory: Path, *, quiet: bool) -> None:
    repo, remote = directory / "repo", directory / "remote.git"
    repo.mkdir()
    _git(directory, "init", "-q", "--bare", "-b", "main", str(remote))
    _git(repo, "init", "-q", "-b", "main")
    if quiet:
        without_background_git_maintenance(remote)
        without_background_git_maintenance(repo)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.test", "commit", "-q", "--allow-empty", "-m", "one")
    _git(repo, "remote", "add", "origin", str(remote))


def test_a_build_that_leaves_a_repository_able_to_start_maintenance_is_refused() -> None:
    with pytest.raises(AssertionError, match="remote.git"):
        built_once((__name__, "loud"), lambda directory: _checkout_with_bare_remote(directory, quiet=False))


def test_a_build_that_stops_only_maintenance_auto_is_refused() -> None:
    def build(directory: Path) -> None:
        _checkout_with_bare_remote(directory, quiet=False)
        for repository in (directory / "repo", directory / "remote.git"):
            _git(repository, "config", "maintenance.auto", "false")

    with pytest.raises(AssertionError, match="without_background_git_maintenance"):
        built_once((__name__, "maintenance.auto only"), build)


def test_no_commit_or_push_in_a_quiet_build_starts_background_maintenance(tmp_path: Path) -> None:
    copy_of_built((__name__, "quiet"), lambda directory: _checkout_with_bare_remote(directory, quiet=True), tmp_path)
    repo = tmp_path / "repo"
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "remote.git"))
    trace = tmp_path / "trace2.json"
    env = {**os.environ, "GIT_TRACE2_EVENT": str(trace)}

    _git(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.test",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "two",
        env=env,
    )
    # The push's receiving side runs in the bare remote, which honours only its own settings.
    _git(repo, "push", "-q", "origin", "main", env=env)
    _git(repo, "fetch", "-q", "origin", env=env)

    children = [line for line in trace.read_text(encoding="utf-8").splitlines() if '"event":"child_start"' in line]
    assert any("receive-pack" in line for line in children), "the trace must see the push's receiving side"
    assert not any("maintenance" in line or '"gc"' in line for line in children)

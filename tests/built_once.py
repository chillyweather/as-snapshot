"""Build an expensive, deterministic test input once per process (#1341).

Many test files built the same input for every test: a fixture run of the
pipeline, a seeded state directory, a rendered review. ``built_once`` runs
such a build once per pytest process, and ``copy_of_built`` gives a test its
own copy, so a test may still write to what it gets.

Use it only for a build that is deterministic and whose result holds no path
of the directory it was built in. A test about the build itself (that it is
deterministic, idempotent, or leaves something alone) runs the build itself.

A Weekly Report's lock file is keyed by its output directory's path, so a
copy has none of the locks the build's transactions left. ``copy_of_built``
opens and closes one transaction on each copied directory whose build has
one, so a test meets a lock that exists and is free, as in an output
directory that has had a run, and not one that never had any.

A build that makes a Git repository calls ``without_background_git_maintenance``
on it before its first commit, fetch or push; ``built_once`` refuses a build
that left a repository without it.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from collections.abc import Callable
from collections.abc import Hashable
from pathlib import Path

from autoscout.weekly_report import WeeklyReportStore

_BUILT: dict[Hashable, Path] = {}
_REPORT_LOCKED: dict[Path, tuple[Path, ...]] = {}
# Each setting a repository of a build must hold false in its own config (#1341, #1373).
_QUIET_GIT_SETTINGS = ("maintenance.auto", "receive.autogc")


def built_once(key: Hashable, build: Callable[[Path], object]) -> Path:
    """The directory *build* filled, built at most once per process for *key*.

    Every test of the process shares the directory: read it, or take a copy
    with ``copy_of_built``. Never write to it.
    """
    built = _BUILT.get(key)
    if built is None:
        directory = Path(tempfile.mkdtemp(prefix="built-once-"))
        build(directory)
        _refuse_background_git_maintenance(directory)
        _REPORT_LOCKED[directory] = _directories_with_a_report_lock(directory)
        built = _BUILT[key] = directory
    return built


def copy_of_built(key: Hashable, build: Callable[[Path], object], destination: Path) -> Path:
    """Copy the directory ``built_once(key, build)`` gives into *destination*, which may exist."""
    built = built_once(key, build)
    shutil.copytree(built, destination, symlinks=True, dirs_exist_ok=True)
    for relative in _REPORT_LOCKED[built]:
        with WeeklyReportStore(destination / relative).transaction("copy-of-built"):
            pass
    return destination


def _directories_with_a_report_lock(directory: Path) -> tuple[Path, ...]:
    """Each directory of the build, relative to it, that a Weekly Report transaction left a lock for."""
    candidates = [directory, *(path for path in directory.rglob("*") if path.is_dir() and not path.is_symlink())]
    return tuple(
        path.relative_to(directory) for path in candidates if WeeklyReportStore(path).transaction_lock_path().exists()
    )


def without_background_git_maintenance(repository: Path) -> None:
    """Keep every later Git command from starting maintenance in *repository*, a checkout or a bare one.

    A commit or fetch in a repository, or a push into it, starts ``git
    maintenance run --auto --detach``, which can take and drop
    ``objects/maintenance.lock`` after the command returned, while tests
    already copy the build: the copy lists a file that is gone when it comes
    to copy it, or copies one in mid-write. The setting is the repository's
    own because a local push does not pass ``-c`` settings (nor
    ``GIT_CONFIG_COUNT`` ones) on to the receiving side; every copy keeps it.

    ``maintenance.auto`` alone is not enough: on Git 2.43 the receiving side
    of a push (``receive-pack``) starts ``git gc --auto --quiet`` directly,
    which ignores ``maintenance.auto`` (newer Git routes it through ``git
    maintenance``), so ``receive.autogc`` is turned off as well, whatever the
    Git version (#1373).
    """
    for setting in _QUIET_GIT_SETTINGS:
        subprocess.run(["git", "config", setting, "false"], cwd=repository, check=True, capture_output=True)


def _refuse_background_git_maintenance(directory: Path) -> None:
    for git_dir in _git_dirs(directory):
        if any(_local_bool(git_dir, setting) != "false" for setting in _QUIET_GIT_SETTINGS):
            raise AssertionError(
                f"The build left {git_dir} able to start background Git maintenance;"
                " call without_background_git_maintenance on it before its first commit, fetch or push."
            )


def _local_bool(git_dir: Path, setting: str) -> str:
    return subprocess.run(
        ["git", f"--git-dir={git_dir}", "config", "--local", "--type=bool", "--get", setting],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()


def _git_dirs(directory: Path) -> list[Path]:
    return sorted(
        head.parent
        for head in directory.rglob("HEAD")
        if (head.parent / "objects").is_dir() and (head.parent / "refs").is_dir()
    )

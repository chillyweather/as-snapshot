"""State a pulled commit changed is brought into the SQLite database before a run uses it (#1331).

On 2026-12-05 a commit made in a worktree changed a state file; the run
server pulled it, searched for hours and then could not export, because the
files no longer carried the digest of the database's last export. The run
now imports such state when that provably loses nothing, and otherwise
stops before it collects anything.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from state_store_support import seed_state
from state_store_support import state_snapshot

from autoscout.state_store import EXPORT_CURRENT
from autoscout.state_store import SQLITE_BACKEND
from autoscout.state_store import STATE_BACKEND_ENV
from autoscout.state_store import STATE_DATABASE_ENV
from autoscout.state_store import BackendSelection
from autoscout.state_store import Collection
from autoscout.state_store import cut_over_to_sqlite
from autoscout.state_store import inspect_state_store
from autoscout.state_store import open_state_store
from autoscout.state_store import rebuild_from_json
from autoscout.state_store.committed_state import canonical_digest_at
from autoscout.state_store.json_backend import stored_state_digest
from autoscout.state_store.layout import shard_relative_path
from autoscout.state_store.pulled_state import IMPORTED
from autoscout.state_store.pulled_state import NOT_NEEDED
from autoscout.state_store.pulled_state import REASON_DATABASE_CHANGED
from autoscout.state_store.pulled_state import REASON_EXPORT_NOT_IN_HISTORY
from autoscout.state_store.pulled_state import REASON_FILES_NOT_COMMITTED
from autoscout.state_store.pulled_state import REFUSED
from autoscout.state_store.pulled_state import import_pulled_state

ALPHA = {"candidate_id": "candidate-aaaaaaaaaaaaaaaaaaaaaaaa", "identity_key": "alpha|one", "title": "Alpha"}
BETA = {"candidate_id": "candidate-bbbbbbbbbbbbbbbbbbbbbbbb", "identity_key": "beta|two", "title": "Beta"}
SQLITE = BackendSelection(SQLITE_BACKEND, "default")


@pytest.fixture(autouse=True)
def database_dir(tmp_path, monkeypatch) -> Path:
    """Keep every default database in the test's directory, and select nothing through the environment."""
    from autoscout.state_store import sqlite_location

    directory = tmp_path / "databases"
    monkeypatch.setattr(sqlite_location, "DEFAULT_DATABASE_DIR", directory)
    monkeypatch.delenv(STATE_BACKEND_ENV, raising=False)
    monkeypatch.delenv(STATE_DATABASE_ENV, raising=False)
    monkeypatch.delenv(sqlite_location.DATABASE_DIR_ENV, raising=False)
    return directory


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "maintenance.auto=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _server(tmp_path: Path) -> Path:
    """A repository whose state directory is cut over to SQLite and committed as exported: the run server."""
    state_dir = tmp_path / "state"
    seed_state(state_dir, candidate_history=[ALPHA])
    rebuild_from_json(state_dir, selection=SQLITE)
    cut_over_to_sqlite(state_dir)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "state")
    _git(tmp_path, "commit", "-q", "-m", "exported state")
    return state_dir


def _shard(state_dir: Path) -> Path:
    return state_dir / shard_relative_path(ALPHA["candidate_id"])


def _change_alpha(state_dir: Path, title: str) -> None:
    shard = _shard(state_dir)
    shard.write_text(shard.read_text(encoding="utf-8").replace('"Alpha"', f'"{title}"'), encoding="utf-8")


def _pull(tmp_path: Path, state_dir: Path, title: str = "Pulled") -> None:
    """What a pull of a commit made elsewhere does: newer committed files, the database unchanged."""
    _change_alpha(state_dir, title)
    _git(tmp_path, "commit", "-q", "-am", "state changed elsewhere")


def _titles(state_dir: Path) -> list[str]:
    return [record["title"] for record in open_state_store(state_dir, SQLITE).read(Collection.CANDIDATE_HISTORY)]


def _change_seq(state_dir: Path) -> int | None:
    return inspect_state_store(state_dir, SQLITE).change_seq


def test_a_digest_read_from_a_commit_is_the_digest_of_the_same_files_on_disk(tmp_path):
    state_dir = _server(tmp_path)

    assert canonical_digest_at(state_dir, "HEAD") == stored_state_digest(state_dir)
    _pull(tmp_path, state_dir)
    assert canonical_digest_at(state_dir, "HEAD") == stored_state_digest(state_dir)
    assert canonical_digest_at(state_dir, "HEAD~1") != stored_state_digest(state_dir)


def test_state_as_the_last_export_left_it_needs_nothing_and_changes_nothing(tmp_path):
    state_dir = _server(tmp_path)
    before = _change_seq(state_dir)

    result = import_pulled_state(state_dir, SQLITE)

    assert result.status == NOT_NEEDED
    assert _change_seq(state_dir) == before


def test_a_pulled_commit_is_imported_into_a_database_unchanged_since_its_export(tmp_path):
    state_dir = _server(tmp_path)
    exported = _git(tmp_path, "rev-parse", "HEAD").strip()
    _pull(tmp_path, state_dir)

    result = import_pulled_state(state_dir, SQLITE)

    assert result.status == IMPORTED
    assert result.to_dict() == {"status": IMPORTED, "exported_commit": exported[:12], "commits_imported": 1}
    assert _titles(state_dir) == ["Pulled"]
    assert inspect_state_store(state_dir, SQLITE).export_status == EXPORT_CURRENT
    assert _git(tmp_path, "status", "--porcelain", "--", "state") == ""


def test_several_pulled_commits_are_imported_together(tmp_path):
    state_dir = _server(tmp_path)
    _pull(tmp_path, state_dir, "First")
    shard = _shard(state_dir)
    shard.write_text(shard.read_text(encoding="utf-8").replace('"First"', '"Second"'), encoding="utf-8")
    _git(tmp_path, "commit", "-q", "-am", "another change elsewhere")

    result = import_pulled_state(state_dir, SQLITE)

    assert result.status == IMPORTED and result.commits_imported == 2
    assert _titles(state_dir) == ["Second"]


def test_a_database_that_changed_after_its_export_is_never_rebuilt_over(tmp_path):
    state_dir = _server(tmp_path)
    # A run that wrote the database and stopped before its export.
    store = open_state_store(state_dir, SQLITE)
    store.replace(Collection.CANDIDATE_HISTORY, [ALPHA, BETA])
    _pull(tmp_path, state_dir)
    before = _change_seq(state_dir)

    result = import_pulled_state(state_dir, SQLITE)

    assert (result.status, result.reason) == (REFUSED, REASON_DATABASE_CHANGED)
    assert _change_seq(state_dir) == before
    assert sorted(_titles(state_dir)) == ["Alpha", "Beta"]


def test_files_that_differ_from_head_are_never_imported(tmp_path):
    state_dir = _server(tmp_path)
    _change_alpha(state_dir, "Hand edit")

    result = import_pulled_state(state_dir, SQLITE)

    assert (result.status, result.reason) == (REFUSED, REASON_FILES_NOT_COMMITTED)
    assert _titles(state_dir) == ["Alpha"]


def test_an_export_no_commit_holds_is_never_rebuilt_over(tmp_path):
    state_dir = _server(tmp_path)
    # The database moves on and exports, but that export is never committed; then other state is committed.
    store = open_state_store(state_dir, SQLITE)
    store.replace(Collection.CANDIDATE_HISTORY, [ALPHA, BETA])
    from autoscout.state_store import export_json

    export_json(state_dir, SQLITE)
    _git(tmp_path, "checkout", "-q", "--", "state")
    _git(tmp_path, "clean", "-qfd", "--", "state")
    _pull(tmp_path, state_dir)

    result = import_pulled_state(state_dir, SQLITE)

    assert (result.status, result.reason) == (REFUSED, REASON_EXPORT_NOT_IN_HISTORY)
    assert sorted(_titles(state_dir)) == ["Alpha", "Beta"]


def test_the_json_backend_is_never_looked_at(tmp_path):
    state_dir = tmp_path / "state"
    seed_state(state_dir, candidate_history=[ALPHA])

    result = import_pulled_state(state_dir, BackendSelection("json", "default"))

    assert result.status == NOT_NEEDED


# ── The weekly run ───────────────────────────────────────────────────────────


def _weekly_server(tmp_path: Path) -> tuple[Path, Path, Any]:
    from test_weekly_workflow import _write_capture_fixture
    from test_weekly_workflow import _write_codex_fixture_config
    from test_weekly_workflow import _write_extraction_fixture

    from autoscout.weekly_workflow import deterministic_adapters

    config = _write_codex_fixture_config(tmp_path)
    output_dir = tmp_path / "run"
    seed_state(output_dir, candidate_history=[ALPHA])
    rebuild_from_json(output_dir, selection=SQLITE)
    cut_over_to_sqlite(output_dir)
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", "run")
    _git(tmp_path, "commit", "-q", "-m", "exported state")
    _write_capture_fixture(tmp_path, output_dir)
    adapters = deterministic_adapters()
    adapters.capture.prepare(config, output_dir, live=False)
    _write_extraction_fixture(output_dir)
    return config, output_dir, adapters


def test_a_weekly_run_imports_a_pulled_commit_before_it_opens_its_store_and_completes(tmp_path):
    from autoscout.weekly_workflow import STATE_IMPORT_STAGE
    from autoscout.weekly_workflow import run_weekly_workflow

    config, output_dir, adapters = _weekly_server(tmp_path)
    _pull(tmp_path, output_dir)

    result = run_weekly_workflow(config, output_dir, output_dir, adapters=adapters)

    assert result.outcome.value.startswith("completed/"), result.failed_stage
    stages = [entry["stage"] for entry in result.log]
    assert stages.index(STATE_IMPORT_STAGE) < stages.index("operation-start")
    imported = next(entry for entry in result.log if entry["stage"] == STATE_IMPORT_STAGE)
    assert imported["status"] == "ok" and imported["detail"]["commits_imported"] == 1
    assert any(entry["stage"] == "state-export" and entry["status"] == "ok" for entry in result.log)
    assert "Pulled" in _titles(output_dir)


def test_a_weekly_run_on_state_it_cannot_import_stops_before_it_collects(tmp_path):
    from autoscout.weekly_workflow import STATE_IMPORT_STAGE
    from autoscout.weekly_workflow import run_weekly_workflow

    config, output_dir, adapters = _weekly_server(tmp_path)
    _change_alpha(output_dir, "Hand edit")
    before = state_snapshot(output_dir)

    result = run_weekly_workflow(config, output_dir, output_dir, adapters=adapters)

    assert result.failed_stage == STATE_IMPORT_STAGE
    assert any(entry.get("reason") == REASON_FILES_NOT_COMMITTED for entry in result.log)
    assert not any(entry["stage"] == "operation-start" for entry in result.log)
    assert state_snapshot(output_dir) == before
    assert _titles(output_dir) == ["Alpha"]


def test_the_stage_bounds_an_attempt_and_the_report_says_why_the_search_did_not_start():
    from autoscout.russian_edition_health import ATTEMPT_BOUNDARY_STAGES
    from autoscout.russian_workflow import intervention_message
    from autoscout.weekly_workflow import STATE_IMPORT_STAGE

    assert STATE_IMPORT_STAGE in ATTEMPT_BOUNDARY_STAGES
    message = intervention_message(STATE_IMPORT_STAGE, REASON_FILES_NOT_COMMITTED)
    assert "вне этого сервера" in message and "поиск не запускался" in message

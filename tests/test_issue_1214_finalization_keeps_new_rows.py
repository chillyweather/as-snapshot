"""Issue #1214: a decision staged while its consumer runs is never dropped.

Feedback finalization and the full pipeline consume the pending editor rows
they read. A row ``record-feedback --confirmed-by-editor`` appends in
between stays pending and is applied by the next run; a Candidate History
value another writer stores in between is kept. Pending rows rewritten
underneath refuse the consumer: before it writes anything when found early,
and as a case for recovery when found after history was written.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from state_store_support import read_state
from state_store_support import seed_state
from state_store_support import state_snapshot
from test_issue_279_feedback_finalization import _build_60_candidate_scenario

import autoscout.feedback_finalization as feedback_finalization
import autoscout.pipeline as pipeline
from autoscout.__main__ import STATE_STORE_REFUSED_EXIT_CODE
from autoscout.__main__ import main
from autoscout.state_store import Collection
from autoscout.state_store import open_state_store
from autoscout.weekly_report import WeeklyReportStore


def _run_mvp(config: Path, output: Path, state: Path) -> int:
    return main(["run-mvp", "--config", str(config), "--output-dir", str(output), "--state-dir", str(state)])


def _record(state: Path, identity_key: str, status: str, note: str) -> int:
    return main(
        [
            "record-feedback",
            "--identity-key",
            identity_key,
            "--status",
            status,
            "--note",
            note,
            "--state-dir",
            str(state),
            "--confirmed-by-editor",
        ]
    )


def _status(state: Path, identity_key: str) -> str:
    record = next(row for row in read_state(state, "candidate_history") if row["identity_key"] == identity_key)
    return str(record.get("editor_status", ""))


def _keys(rows: list[dict]) -> list[str]:
    return [row["identity_key"] for row in rows]


def _scenario(tmp_path: Path) -> tuple[Path, Path, Path, str, str]:
    """A completed weekly run with decision A pending; returns the keys of A and B."""
    config, output, state = _build_60_candidate_scenario(tmp_path)
    assert _run_mvp(config, output, state) == 0
    candidates = json.loads((output / "scouting-candidates.json").read_text(encoding="utf-8"))
    first, second = [row["identity_key"] for row in candidates if row["update_delta"] == "new"][:2]
    assert _record(state, first, "interested", "Decision A.") == 0
    return config, output, state, first, second


def _once(hook: Callable[[], None]) -> Callable[[], None]:
    called = False

    def run() -> None:
        nonlocal called
        if not called:
            called = True
            hook()

    return run


def _hook_finalization(monkeypatch: pytest.MonkeyPatch, hook: Callable[[], None]) -> list[bool]:
    """Run *hook* once after finalization read the pending rows and before it writes state."""
    real = feedback_finalization._apply_feedback_to_candidates
    once = _once(hook)
    ran: list[bool] = []

    def apply(candidates, pending_by_id):
        once()
        ran.append(True)
        return real(candidates, pending_by_id)

    monkeypatch.setattr(feedback_finalization, "_apply_feedback_to_candidates", apply)
    return ran


def test_decision_staged_during_finalization_stays_pending_and_is_applied_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, output, state, first, second = _scenario(tmp_path)
    ran = _hook_finalization(monkeypatch, lambda: _record(state, second, "reject", "Decision B."))

    assert _run_mvp(config, output, state) == 0
    assert ran, "the run did not take the finalization path"
    assert _keys(read_state(state, "pending_editor_rows")) == [second]
    assert _keys(read_state(state, "archived_editor_rows")) == [first]
    assert _status(state, first) == "interested"
    assert _status(state, second) == ""

    assert _run_mvp(config, output, state) == 0
    assert read_state(state, "pending_editor_rows") == []
    assert sorted(_keys(read_state(state, "archived_editor_rows"))) == sorted([first, second])
    assert _status(state, first) == "interested"
    assert _status(state, second) == "reject"


def test_row_staged_after_the_pipeline_read_its_state_stays_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, output, state = _build_60_candidate_scenario(tmp_path)
    history_keys = _keys(read_state(state, "candidate_history"))
    first, second = history_keys[0], history_keys[1]
    assert _record(state, first, "interested", "Decision A.") == 0
    real = pipeline.save_run_state

    def save(*args, **kwargs):
        assert _record(state, second, "reject", "Decision B.") == 0
        return real(*args, **kwargs)

    monkeypatch.setattr(pipeline, "save_run_state", save)
    # No report yet: the run takes the full pipeline and consumes A.
    assert _run_mvp(config, output, state) == 0
    assert _keys(read_state(state, "pending_editor_rows")) == [second]
    assert _keys(read_state(state, "archived_editor_rows")) == [first]
    assert _status(state, second) == ""

    monkeypatch.setattr(pipeline, "save_run_state", real)
    assert _run_mvp(config, output, state) == 0
    assert read_state(state, "pending_editor_rows") == []
    assert _status(state, second) == "reject"


def test_history_value_stored_during_finalization_survives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config, output, state, first, second = _scenario(tmp_path)

    def learn() -> None:
        store = open_state_store(state)
        for key in (first, second):
            record = next(row for row in store.read(Collection.CANDIDATE_HISTORY) if row["identity_key"] == key)
            store.upsert_candidate({**record, "learned_by_another_writer": key})

    # The value lands after finalization's checks and just before it opens
    # its report transaction, the latest point another writer can reach.
    once = _once(learn)
    ran: list[str] = []

    class HookedReportStore(WeeklyReportStore):
        @contextmanager
        def transaction(self, purpose: str = "feedback") -> Iterator[None]:
            if purpose == "feedback":
                once()
                ran.append(purpose)
            with super().transaction(purpose):
                yield

    monkeypatch.setattr(feedback_finalization, "WeeklyReportStore", HookedReportStore)
    assert _run_mvp(config, output, state) == 0
    assert ran, "the run did not take the finalization path"
    history = {row["identity_key"]: row for row in read_state(state, "candidate_history")}
    assert history[first]["learned_by_another_writer"] == first
    assert history[second]["learned_by_another_writer"] == second
    assert history[first]["editor_status"] == "interested"


def test_rewritten_pending_rows_refuse_finalization_and_write_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, output, state, first, _second = _scenario(tmp_path)
    before: dict[str, object] = {}

    def rewrite() -> None:
        (row,) = read_state(state, "pending_editor_rows")
        seed_state(state, pending_editor_rows=[{**row, "Editor Note": "Rewritten underneath."}])
        before.update(state_snapshot(state))

    _hook_finalization(monkeypatch, rewrite)
    capsys.readouterr()
    assert _run_mvp(config, output, state) == STATE_STORE_REFUSED_EXIT_CODE
    assert "pending editor rows changed" in capsys.readouterr().out
    assert state_snapshot(state) == before
    assert not (state / ".feedback-archive-transaction.json").exists()
    # The report transaction closed as it opened: the next run is not blocked.
    assert not (output / ".weekly-report-transaction.json").exists()
    assert _status(state, first) == ""

    assert _run_mvp(config, output, state) == 0
    assert read_state(state, "pending_editor_rows") == []
    assert _status(state, first) == "interested"


def _rewrite_pending(state: Path) -> None:
    """Rewrite the one pending row in place, as an identity correction rekeying it would."""
    (row,) = read_state(state, "pending_editor_rows")
    seed_state(state, pending_editor_rows=[{**row, "Editor Note": "Rewritten underneath."}])


def _report_files(output: Path) -> dict[str, bytes]:
    """Every file of the output directory but the report transaction's own marker."""
    return {
        path.relative_to(output).as_posix(): path.read_bytes()
        for path in sorted(output.rglob("*"))
        if path.is_file() and path.name != ".weekly-report-transaction.json"
    }


def test_rows_rewritten_while_the_pipeline_collects_refuse_it_before_publishing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, output, state, first, _second = _scenario(tmp_path)
    # The stored report does not answer this run: it takes the full pipeline.
    monkeypatch.setattr(pipeline, "attempt_finalization", lambda *args, **kwargs: "skipped")
    real_collect = pipeline.collect_sources
    before: dict[str, object] = {}

    def collect(*args, **kwargs):
        result = real_collect(*args, **kwargs)
        _rewrite_pending(state)
        before["state"] = state_snapshot(state)
        before["report"] = _report_files(output)
        return result

    monkeypatch.setattr(pipeline, "collect_sources", collect)
    capsys.readouterr()
    assert _run_mvp(config, output, state) == STATE_STORE_REFUSED_EXIT_CODE
    out = capsys.readouterr().out
    assert "the run published no report" in out
    assert state_snapshot(state) == before["state"]
    assert _report_files(output) == before["report"]
    # The refused run left the report as it was, so it does not block the next run.
    assert not (output / ".weekly-report-transaction.json").exists()
    assert _status(state, first) == ""

    monkeypatch.setattr(pipeline, "collect_sources", real_collect)
    assert _run_mvp(config, output, state) == 0
    assert read_state(state, "pending_editor_rows") == []
    assert _status(state, first) == "interested"


def test_rows_rewritten_between_finalization_commits_are_reported_for_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config, output, state, first, _second = _scenario(tmp_path)
    real_update = feedback_finalization._update_per_run_artifacts

    # The run's files are written between the history commit and the archive commit.
    def update(*args, **kwargs):
        real_update(*args, **kwargs)
        _rewrite_pending(state)

    monkeypatch.setattr(feedback_finalization, "_update_per_run_artifacts", update)
    capsys.readouterr()
    assert _run_mvp(config, output, state) == STATE_STORE_REFUSED_EXIT_CODE
    out = capsys.readouterr().out
    assert "already hold the applied decisions" in out
    assert "needs recovery, not a plain re-run" in out
    assert "nothing was written" not in out
    # History holds the decision; the rewritten row is still pending, nothing was archived.
    assert _status(state, first) == "interested"
    (row,) = read_state(state, "pending_editor_rows")
    assert row["identity_key"] == first
    assert row["Editor Note"] == "Rewritten underneath."
    assert read_state(state, "archived_editor_rows") == []
    assert not (state / ".feedback-archive-transaction.json").exists()
    # The report files changed, so the report stays marked in progress (fail closed).
    assert (output / ".weekly-report-transaction.json").exists()

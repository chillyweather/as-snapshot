"""Issue #1203: a «Наблюдать» decision may carry the day to come back to the book.

The date travels with the decision: ``record-feedback --return-date``, a batch
row's ``return_date`` and an ``ingest-feedback`` column stage it on the
returned row, Candidate History keeps it as ``editor_return_date`` while the
latest decision is a dated ``maybe_watch``, and the decision log keeps it in
the entry of that decision.
"""

from __future__ import annotations

import contextlib
import csv
import json
import os
import shutil
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from built_once import copy_of_built
from cli_support import run_cli
from state_store_support import read_state
from state_store_support import seed_state
from state_store_support import state_snapshot
from state_store_support import store_selection

from autoscout.__main__ import main
from autoscout.editor_decisions import DECISION_LOG_FIELD
from autoscout.editor_decisions import RETURN_DATE_FIELD
from autoscout.editor_decisions import apply_return_date
from autoscout.editor_decisions import parse_return_date
from autoscout.editor_decisions import record_returned_decisions
from autoscout.feedback_batch import ResolvedDecision
from autoscout.feedback_batch import payload_digest
from autoscout.feedback_batch import validate_decisions
from autoscout.state_store import SQLITE_BACKEND
from autoscout.state_store import Collection
from autoscout.state_store import StateStoreError
from autoscout.state_store import open_state_store
from autoscout.state_store import state_database_path
from autoscout.state_store.sqlite_schema import SCHEMA_VERSION

RUN_DATE = "2026-07-15"
TITLES = ("City Book", "River Book")


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


class Scenario:
    """A weekly run over two fixture books, with its own state directory."""

    def __init__(self, base: Path, *, shared: bool = True) -> None:
        self.base = base
        self.config = base / "config.json"
        self.output_dir = base / "output"
        self.state_dir = base / "state"
        if shared and os.environ.get("AUTOSCOUT_STATE_BACKEND", "json") == "json":
            # Every test starts from a copy of one such run (#1341): it leaves no path of
            # its directory in what it writes. Under SQLite the state lives in the test's
            # own database, so each test runs it.
            copy_of_built(
                (__name__, date.today().isoformat()), lambda directory: Scenario(directory, shared=False), base
            )
            return
        self.output_dir.mkdir(parents=True)
        self.state_dir.mkdir(parents=True)
        _write_json(
            self.config,
            {
                "run_date": RUN_DATE,
                "sources": [
                    {
                        "name": "TestAwards",
                        "family": "award",
                        "url": "https://example.test/awards",
                        "access_status": "open",
                        "extraction_method": "fixture",
                        "check_frequency": "weekly",
                        "language": "en",
                        "fixture_candidates": [
                            {
                                "title": title,
                                "primary_authors": ["Alex Author"],
                                "source_url": f"https://example.test/awards/{index}",
                                "signal_strength": "shortlist",
                                "evidence_note": "Shortlisted.",
                                "candidate_category": "popular science",
                            }
                            for index, title in enumerate(TITLES)
                        ],
                    }
                ],
            },
        )
        self.run_mvp()

    def run_mvp(self) -> None:
        result = run_cli(
            "run-mvp",
            "--config",
            str(self.config),
            "--output-dir",
            str(self.output_dir),
            "--state-dir",
            str(self.state_dir),
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def record(self, title: str) -> dict[str, Any]:
        return next(record for record in read_state(self.state_dir, "candidate_history") if record["title"] == title)

    def feedback(self, title: str, status: str, note: str, *extra: str) -> list[str]:
        return [
            "record-feedback",
            "--identity-key",
            self.record(title)["identity_key"],
            "--status",
            status,
            "--note",
            note,
            *extra,
            "--state-dir",
            str(self.state_dir),
        ]

    def confirm(self, capsys: pytest.CaptureFixture[str], title: str, status: str, note: str, *extra: str) -> None:
        assert main([*self.feedback(title, status, note, *extra), "--confirmed-by-editor"]) == 0
        capsys.readouterr()


@pytest.fixture
def scenario(tmp_path: Path) -> Scenario:
    return Scenario(tmp_path)


def test_a_watch_decision_with_a_date_is_previewed_stored_and_logged(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    before = state_snapshot(scenario.state_dir)
    argv = scenario.feedback("City Book", "maybe_watch", "Вернуться в конце января.", "--return-date", "2027-01-31")
    assert main(argv) == 3
    assert "return_date=2027-01-31" in capsys.readouterr().out.splitlines()
    assert state_snapshot(scenario.state_dir) == before

    scenario.confirm(capsys, "City Book", "maybe_watch", "Вернуться в конце января.", "--return-date", "2027-01-31")
    (pending,) = read_state(scenario.state_dir, "pending_editor_rows")
    assert pending["Return Date"] == "2027-01-31"
    scenario.run_mvp()

    record = scenario.record("City Book")
    assert record["editor_status"] == "maybe_watch"
    assert record["editor_note"] == "Вернуться в конце января."
    assert record[RETURN_DATE_FIELD] == "2027-01-31"
    (entry,) = record[DECISION_LOG_FIELD]
    assert entry["return_date"] == "2027-01-31"


def test_a_watch_decision_without_a_date_stores_none(scenario: Scenario, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(scenario.feedback("City Book", "maybe_watch", "Подождём.")) == 3
    assert not any(line.startswith("return_date=") for line in capsys.readouterr().out.splitlines())
    scenario.confirm(capsys, "City Book", "maybe_watch", "Подождём.")
    (pending,) = read_state(scenario.state_dir, "pending_editor_rows")
    assert "Return Date" not in pending
    scenario.run_mvp()

    record = scenario.record("City Book")
    assert RETURN_DATE_FIELD not in record
    (entry,) = record[DECISION_LOG_FIELD]
    assert "return_date" not in entry


@pytest.mark.parametrize(
    ("status", "value", "reason"),
    [
        ("interested", "2027-01-31", "return_date_requires_maybe_watch"),
        ("reject", "2027-01-31", "return_date_requires_maybe_watch"),
        ("maybe_watch", "2027-02-30", "invalid_return_date"),
        ("maybe_watch", "31.01.2027", "invalid_return_date"),
        ("maybe_watch", "20270131", "invalid_return_date"),
    ],
)
def test_a_date_on_another_status_or_an_invalid_date_is_refused_and_writes_nothing(
    scenario: Scenario, capsys: pytest.CaptureFixture[str], status: str, value: str, reason: str
) -> None:
    before = state_snapshot(scenario.state_dir)
    argv = scenario.feedback("City Book", status, "Заметка.", "--return-date", value)
    assert main([*argv, "--confirmed-by-editor"]) == 1
    assert capsys.readouterr().out.startswith(f"{reason}:")
    assert state_snapshot(scenario.state_dir) == before


def test_a_past_date_is_allowed(scenario: Scenario, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(scenario.feedback("City Book", "maybe_watch", "Записываю поздно.", "--return-date", "2020-01-01")) == 3


def test_a_later_decision_clears_the_date_and_the_log_keeps_it(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    scenario.confirm(capsys, "City Book", "maybe_watch", "Через год.", "--return-date", "2027-11-24")
    scenario.confirm(capsys, "River Book", "maybe_watch", "Через месяц.", "--return-date", "2026-12-25")
    scenario.run_mvp()
    scenario.confirm(capsys, "City Book", "maybe_watch", "Пока без даты.")
    scenario.confirm(capsys, "River Book", "interested", "Берём.")
    scenario.run_mvp()

    city = scenario.record("City Book")
    assert RETURN_DATE_FIELD not in city
    assert [entry.get("return_date") for entry in city[DECISION_LOG_FIELD]] == ["2027-11-24", None]
    river = scenario.record("River Book")
    assert RETURN_DATE_FIELD not in river
    assert [entry.get("return_date") for entry in river[DECISION_LOG_FIELD]] == ["2026-12-25", None]


def test_the_full_pipeline_path_stores_the_date_like_finalization(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    scenario.confirm(capsys, "City Book", "maybe_watch", "Через год.", "--return-date", "2027-11-24")
    # A fresh output directory makes run-mvp consume the row in the full pipeline.
    shutil.rmtree(scenario.output_dir)
    scenario.output_dir.mkdir()
    scenario.run_mvp()

    record = scenario.record("City Book")
    assert record[RETURN_DATE_FIELD] == "2027-11-24"
    assert [entry.get("return_date") for entry in record[DECISION_LOG_FIELD]] == ["2027-11-24"]


def test_an_old_watch_record_without_the_field_is_left_as_it_was(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    history = read_state(scenario.state_dir, "candidate_history")
    for record in history:
        if record["title"] == "City Book":
            record.update(editor_status="maybe_watch", editor_note="Старая заметка.")
    seed_state(scenario.state_dir, candidate_history=history)
    before = scenario.record("City Book")
    scenario.run_mvp()

    after = scenario.record("City Book")
    assert RETURN_DATE_FIELD not in after and DECISION_LOG_FIELD not in after
    assert {key: after[key] for key in ("editor_status", "editor_note")} == {
        key: before[key] for key in ("editor_status", "editor_note")
    }


# ── The batch ────────────────────────────────────────────────────────────────


def _batch(scenario: Scenario, rows: list[dict[str, Any]], *extra: str) -> int:
    path = scenario.base / "decisions.json"
    _write_json(path, rows)
    return main(["record-feedback-batch", "--decisions", str(path), "--state-dir", str(scenario.state_dir), *extra])


def _digest_line(output: str) -> str:
    (line,) = [line for line in output.splitlines() if line.startswith("batch_digest=")]
    return line.removeprefix("batch_digest=")


def test_a_batch_row_carries_the_date_through_preview_digest_and_stage(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    key = scenario.record("City Book")["identity_key"]
    rows = [{"identity_key": key, "status": "maybe_watch", "note": "Ближе к Лондону.", "return_date": "2027-01-31"}]
    assert _batch(scenario, rows) == 3
    output = capsys.readouterr().out
    assert "return_date=2027-01-31" in output.splitlines()
    digest = _digest_line(output)

    assert _batch(scenario, [{**rows[0], "return_date": "2027-02-28"}]) == 3
    assert _digest_line(capsys.readouterr().out) != digest

    assert _batch(scenario, rows, "--confirmed-by-editor", "--digest", digest) == 0
    capsys.readouterr()
    (pending,) = read_state(scenario.state_dir, "pending_editor_rows")
    assert pending["Return Date"] == "2027-01-31"
    scenario.run_mvp()
    assert scenario.record("City Book")[RETURN_DATE_FIELD] == "2027-01-31"


def _row_preview_lines(output: str, prefixes: tuple[str, ...]) -> dict[str, list[str]]:
    """Each batch row's preview lines that start with one of *prefixes*, by row number."""
    rows: dict[str, list[str]] = {}
    current = ""
    for line in output.splitlines():
        if line.startswith("row="):
            current = line.removeprefix("row=")
            rows[current] = []
        elif current and line.startswith(prefixes):
            rows[current].append(line)
    return rows


def test_a_batch_previews_each_row_against_the_date_the_rows_before_it_leave(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    key = scenario.record("City Book")["identity_key"]
    rows = [
        {"identity_key": key, "status": "maybe_watch", "note": "В январе.", "return_date": "2027-01-31"},
        {"identity_key": key, "status": "maybe_watch", "note": "Без даты."},
        {"identity_key": key, "status": "maybe_watch", "note": "В марте.", "return_date": "2027-03-01"},
        {"identity_key": key, "status": "interested", "note": "Берём."},
    ]
    before = state_snapshot(scenario.state_dir)
    assert _batch(scenario, rows) == 3
    lines = _row_preview_lines(capsys.readouterr().out, ("return_date", "current_return_date"))
    assert lines == {
        "1": ["return_date=2027-01-31"],
        "2": ["current_return_date=2027-01-31", "return_date_removed=true"],
        "3": ["return_date=2027-03-01"],
        "4": ["current_return_date=2027-03-01", "return_date_removed=true"],
    }
    assert state_snapshot(scenario.state_dir) == before


def test_a_batch_row_with_a_date_on_another_status_fails_the_whole_batch(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [
        {"identity_key": scenario.record("City Book")["identity_key"], "status": "maybe_watch", "note": "Ждём."},
        {
            "identity_key": scenario.record("River Book")["identity_key"],
            "status": "interested",
            "note": "Запросить сейчас.",
            "return_date": "2027-01-31",
        },
    ]
    before = state_snapshot(scenario.state_dir)
    assert _batch(scenario, rows) == 1
    output = capsys.readouterr().out
    assert "invalid_row row=2 return_date_requires_maybe_watch" in output
    assert state_snapshot(scenario.state_dir) == before


def test_the_digest_of_a_row_without_a_date_does_not_change() -> None:
    (decision,), errors = validate_decisions([{"identity_key": "k", "status": "maybe_watch", "note": "Ждём."}])
    assert not errors
    undated = payload_digest([ResolvedDecision(decision, "k", "identity_key", ())])
    (dated,), errors = validate_decisions(
        [{"identity_key": "k", "status": "maybe_watch", "note": "Ждём.", "return_date": "2027-01-31"}]
    )
    assert not errors
    blank = validate_decisions([{"identity_key": "k", "status": "maybe_watch", "note": "Ждём.", "return_date": ""}])
    assert payload_digest([ResolvedDecision(blank[0][0], "k", "identity_key", ())]) == undated
    assert payload_digest([ResolvedDecision(dated, "k", "identity_key", ())]) != undated


# ── ingest-feedback ──────────────────────────────────────────────────────────


def test_ingest_feedback_reads_a_return_date_column_and_refuses_it_on_another_status(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    path = scenario.base / "feedback.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Candidate ID", "Editor Status", "Editor Note", "Return date"])
        writer.writerow([scenario.record("City Book")["identity_key"], "maybe_watch", "Через год.", "2027-11-24"])
        writer.writerow([scenario.record("River Book")["identity_key"], "reject", "Нет.", "2027-11-24"])
    assert main(["ingest-feedback", "--csv", str(path), "--state-dir", str(scenario.state_dir)]) == 1
    output = capsys.readouterr().out.splitlines()
    assert "invalid_return_date_rows=1" in output
    city, river = read_state(scenario.state_dir, "pending_editor_rows")
    assert city["Return Date"] == "2027-11-24"
    assert "Return Date" not in river


# ── The rules on one record ──────────────────────────────────────────────────


def test_parse_return_date_accepts_only_one_iso_day() -> None:
    assert parse_return_date(" 2027-01-31 ") == "2027-01-31"
    assert parse_return_date("2027-1-31") is None
    assert parse_return_date("") is None


def test_a_row_without_a_status_leaves_the_date_alone() -> None:
    record = {"editor_status": "maybe_watch", RETURN_DATE_FIELD: "2027-01-31"}
    apply_return_date(record, {"Editor Note": "Только заметка."})
    assert record[RETURN_DATE_FIELD] == "2027-01-31"
    apply_return_date(record, {"Editor Status": "maybe_watch", "Return Date": "2027-03-01"})
    assert record[RETURN_DATE_FIELD] == "2027-03-01"
    apply_return_date(record, {"Editor Status": "reject", "Return Date": "2027-03-01"})
    assert RETURN_DATE_FIELD not in record


def test_a_retried_consumption_of_a_dated_row_adds_nothing() -> None:
    row = {
        "identity_key": "x",
        "Editor Status": "maybe_watch",
        "Editor Note": "Ждём.",
        "Return Date": "2027-01-31",
        "Decision Date": "2026-11-25",
    }
    record: dict[str, Any] = {"identity_key": "x", "editor_status": "maybe_watch", "editor_note": "Ждём."}
    apply_return_date(record, row)
    record_returned_decisions(record, "", "", [row])
    record_returned_decisions(record, "maybe_watch", "Ждём.", [row], "2027-01-31")
    assert record[DECISION_LOG_FIELD] == [
        {
            "status": "maybe_watch",
            "note": "Ждём.",
            "decision_date": "2026-11-25",
            "description_digest": None,
            "return_date": "2027-01-31",
        }
    ]
    # The same row with another return date is a new decision, not a retry.
    redated = {**row, "Return Date": "2027-02-28"}
    record_returned_decisions(record, "maybe_watch", "Ждём.", [redated], "2027-01-31")
    assert len(record[DECISION_LOG_FIELD]) == 2


# ── The SQLite State Store ───────────────────────────────────────────────────

_DATED = {
    "candidate_id": "candidate-aaaaaaaaaaaaaaaaaaaaaaaa",
    "identity_key": "alpha|one",
    "title": "Alpha",
    "editor_status": "maybe_watch",
    "editor_note": "Ждём.",
    RETURN_DATE_FIELD: "2027-01-31",
    DECISION_LOG_FIELD: [
        {"decision_date": None, "description_digest": None, "note": "", "status": "reject"},
        {
            "decision_date": "2026-11-25",
            "description_digest": "",
            "note": "Ждём.",
            "return_date": "2027-01-31",
            "status": "maybe_watch",
        },
    ],
}


def _back_to_version_2(database: Path) -> None:
    """Undo the version 3 migration, as a database written before #1203 is.

    The connection is closed before the function returns, so no WAL or shared-memory
    file outlives it until garbage collection (a ``with`` on a connection only commits).
    """
    with contextlib.closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("DROP VIEW decision_log")
        conn.execute("ALTER TABLE editor_decisions DROP COLUMN return_date")
        conn.execute(
            "CREATE VIEW decision_log AS SELECT history.candidate_id, decisions.position, decisions.status, "
            "decisions.note, decisions.decision_date, decisions.description_digest FROM editor_decisions AS decisions "
            "JOIN candidate_history AS history ON history.record_id = decisions.record_id"
        )
        conn.execute("DELETE FROM schema_version WHERE version = 3")


def test_the_sqlite_store_migrates_a_version_2_database_and_keeps_a_dated_entry(tmp_path: Path) -> None:
    selection = store_selection(SQLITE_BACKEND, tmp_path)
    state_dir = tmp_path / "state"
    undated = {**_DATED, DECISION_LOG_FIELD: _DATED[DECISION_LOG_FIELD][:1]}
    undated.pop(RETURN_DATE_FIELD)
    open_state_store(state_dir, selection).replace(Collection.CANDIDATE_HISTORY, [undated])
    _back_to_version_2(state_database_path(state_dir, selection))

    store = open_state_store(state_dir, selection)
    assert store.read(Collection.CANDIDATE_HISTORY) == [undated]
    store.replace(Collection.CANDIDATE_HISTORY, [_DATED])
    assert open_state_store(state_dir, selection).read(Collection.CANDIDATE_HISTORY) == [_DATED]
    with sqlite3.connect(state_database_path(state_dir, selection)) as conn:
        assert conn.execute("SELECT max(version) FROM schema_version").fetchone() == (SCHEMA_VERSION,)
        assert conn.execute("SELECT return_date FROM decision_log ORDER BY position").fetchall() == [
            (None,),
            ("2027-01-31",),
        ]


def test_the_sqlite_store_refuses_a_null_return_date_in_an_entry(tmp_path: Path) -> None:
    selection = store_selection(SQLITE_BACKEND, tmp_path)
    entry = {**_DATED[DECISION_LOG_FIELD][1], "return_date": None}
    with pytest.raises(StateStoreError, match="optional string return_date"):
        open_state_store(tmp_path / "state", selection).replace(
            Collection.CANDIDATE_HISTORY, [{**_DATED, DECISION_LOG_FIELD: [entry]}]
        )


# ── A note-only row after a dated decision ───────────────────────────────────


def _ingest(scenario: Scenario, header: list[str], *rows: list[str]) -> int:
    path = scenario.base / "feedback.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return main(["ingest-feedback", "--csv", str(path), "--state-dir", str(scenario.state_dir)])


@pytest.mark.parametrize("in_place", [True, False], ids=["in-place-finalization", "full-pipeline"])
def test_a_note_only_row_after_a_dated_watch_keeps_its_status_and_date_on_both_paths(
    scenario: Scenario, capsys: pytest.CaptureFixture[str], in_place: bool
) -> None:
    scenario.confirm(capsys, "City Book", "maybe_watch", "Через год.", "--return-date", "2027-11-24")
    key = scenario.record("City Book")["identity_key"]
    assert _ingest(scenario, ["Candidate ID", "Editor Note"], [key, "Уточнить права."]) == 0
    capsys.readouterr()
    if not in_place:
        # A fresh output directory makes run-mvp consume the rows in the full pipeline.
        shutil.rmtree(scenario.output_dir)
        scenario.output_dir.mkdir()
    scenario.run_mvp()

    record = scenario.record("City Book")
    assert record["editor_status"] == "maybe_watch"
    assert record["editor_note"] == "Уточнить права."
    assert record[RETURN_DATE_FIELD] == "2027-11-24"
    assert [(entry["status"], entry["note"], entry.get("return_date")) for entry in record[DECISION_LOG_FIELD]] == [
        ("maybe_watch", "Через год.", "2027-11-24"),
        ("maybe_watch", "Уточнить права.", "2027-11-24"),
    ]


# ── An identity merge ────────────────────────────────────────────────────────


def _watch_record(key: str, author: str, return_date: str | None) -> dict[str, Any]:
    record: dict[str, Any] = {
        "candidate_id": f"candidate-{key.split('|')[1].replace(' ', '-')}",
        "identity_key": key,
        "title": "Book",
        "primary_authors": [author],
        "first_seen_date": "2026-11-01",
        "last_seen_date": "2026-11-01",
        "editor_status": "maybe_watch",
        "editor_note": "Ждём.",
        "source_evidence": [{"source_name": "Chart", "signal_strength": "bestseller list"}],
    }
    if return_date:
        record[RETURN_DATE_FIELD] = return_date
    return record


ANN = "book|ann author"
A_AUTHOR = "book|a author"


def _merge(state_dir: Path, correction_dir: Path, *extra: str, resolution: dict[str, Any] | None = None) -> int:
    correction: dict[str, Any] = {
        "source_identity_keys": [ANN, A_AUTHOR],
        "canonical": {"identity_key": ANN, "title": "Book", "primary_authors": ["Ann Author"]},
    }
    if resolution is not None:
        correction["editor_decision_resolution"] = resolution
    path = correction_dir / "correction.json"
    _write_json(path, correction)
    return main(["merge-candidate-identity", "--state-dir", str(state_dir), "--correction-file", str(path), *extra])


def test_different_return_dates_are_a_decision_conflict_the_report_and_the_merge_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from autoscout.probable_duplicates import probable_duplicate_pairs

    records = [_watch_record(ANN, "Ann Author", "2027-01-31"), _watch_record(A_AUTHOR, "A. Author", "2027-03-01")]
    (pair,) = probable_duplicate_pairs(records, {"version": 1, "aliases": {}, "candidates": {}})["pairs"]
    assert pair["conflicting_fields"] == [RETURN_DATE_FIELD]
    assert pair["editor_decisions_conflict"] is True

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    seed_state(state_dir, candidate_history=records)
    before = state_snapshot(state_dir)
    assert _merge(state_dir, tmp_path, "--dry-run") == 1
    assert f"error=conflicting {RETURN_DATE_FIELD} values require explicit resolution" in capsys.readouterr().out
    assert state_snapshot(state_dir) == before

    observed = {
        ANN: {"editor_status": "maybe_watch", "editor_note": "Ждём.", RETURN_DATE_FIELD: "2027-01-31"},
        A_AUTHOR: {"editor_status": "maybe_watch", "editor_note": "Ждём.", RETURN_DATE_FIELD: "2027-03-01"},
    }
    resolution = {"canonical_source_identity_key": A_AUTHOR, "observed_editor_decisions": observed}
    assert _merge(state_dir, tmp_path, resolution=resolution) == 0
    (merged,) = read_state(state_dir, "candidate_history")
    assert merged[RETURN_DATE_FIELD] == "2027-03-01"


def test_a_dated_and_an_undated_record_merge_like_a_note_and_no_note(tmp_path: Path) -> None:
    from autoscout.identity_corrections import history_merge_conflicts

    records = [_watch_record(ANN, "Ann Author", "2027-01-31"), _watch_record(A_AUTHOR, "A. Author", None)]
    assert history_merge_conflicts(records) == []
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    seed_state(state_dir, candidate_history=records)
    assert _merge(state_dir, tmp_path) == 0
    (merged,) = read_state(state_dir, "candidate_history")
    assert merged[RETURN_DATE_FIELD] == "2027-01-31"


# ── The preview of a saved date ──────────────────────────────────────────────


def _date_lines(output: str) -> list[str]:
    prefixes = ("return_date", "current_return_date")
    return [line for line in output.splitlines() if line.startswith(prefixes)]


@pytest.mark.parametrize(
    ("status", "extra", "expected"),
    [
        ("maybe_watch", (), ["current_return_date=2027-01-31", "return_date_removed=true"]),
        ("interested", (), ["current_return_date=2027-01-31", "return_date_removed=true"]),
        (
            "maybe_watch",
            ("--return-date", "2027-03-01"),
            ["return_date=2027-03-01", "current_return_date=2027-01-31", "return_date_changed=true"],
        ),
        ("maybe_watch", ("--return-date", "2027-01-31"), ["return_date=2027-01-31", "current_return_date=2027-01-31"]),
    ],
    ids=["undated-watch", "other-status", "new-date", "same-date"],
)
@pytest.mark.parametrize("consumed", [True, False], ids=["on-the-record", "still-pending"])
def test_the_preview_names_a_saved_date_and_what_the_decision_does_to_it(
    scenario: Scenario,
    capsys: pytest.CaptureFixture[str],
    status: str,
    extra: tuple[str, ...],
    expected: list[str],
    consumed: bool,
) -> None:
    scenario.confirm(capsys, "City Book", "maybe_watch", "Ждём.", "--return-date", "2027-01-31")
    if consumed:
        scenario.run_mvp()
    before = state_snapshot(scenario.state_dir)
    assert main(scenario.feedback("City Book", status, "Новое решение.", *extra)) == 3
    assert _date_lines(capsys.readouterr().out) == expected
    assert state_snapshot(scenario.state_dir) == before

    row = {"identity_key": scenario.record("City Book")["identity_key"], "status": status, "note": "Новое решение."}
    if extra:
        row["return_date"] = extra[1]
    assert _batch(scenario, [row]) == 3
    assert _date_lines(capsys.readouterr().out) == expected
    assert state_snapshot(scenario.state_dir) == before


def test_the_preview_of_a_book_without_a_saved_date_says_nothing_about_one(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    scenario.confirm(capsys, "City Book", "maybe_watch", "Ждём.", "--return-date", "2027-01-31")
    scenario.confirm(capsys, "City Book", "reject", "Нет.")
    assert main(scenario.feedback("City Book", "maybe_watch", "Ждём.")) == 3
    assert _date_lines(capsys.readouterr().out) == []


# ── ingest-feedback: a date without a decision, and a short row ──────────────


def test_ingest_feedback_refuses_a_return_date_on_a_row_without_a_status_or_note(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    city = scenario.record("City Book")["identity_key"]
    river = scenario.record("River Book")["identity_key"]
    header = ["Candidate ID", "Editor Status", "Editor Note", "Return Date"]
    code = _ingest(scenario, header, [city, "maybe_watch", "Через год.", "2027-11-24"], [river, "", "", "2027-11-24"])
    assert code == 1
    output = capsys.readouterr().out.splitlines()
    assert "skipped_empty_rows=0" in output
    assert "invalid_return_date_rows=1" in output
    assert any(line.startswith("invalid_return_date row=3 return_date_requires_maybe_watch") for line in output)
    (staged,) = read_state(scenario.state_dir, "pending_editor_rows")
    assert staged["identity_key"] == city


def test_ingest_feedback_reads_a_cell_a_short_row_never_reached_as_blank(
    scenario: Scenario, capsys: pytest.CaptureFixture[str]
) -> None:
    city = scenario.record("City Book")["identity_key"]
    river = scenario.record("River Book")["identity_key"]
    header = ["Candidate ID", "Editor Status", "Editor Note", "Return Date"]
    # The River row ends before its note and its return date.
    assert _ingest(scenario, header, [city, "maybe_watch", "Ждём."], [river, "reject"]) == 0
    output = capsys.readouterr().out.splitlines()
    assert "invalid_status_rows=0" in output
    assert not any(line.startswith("invalid_return_date") for line in output)
    city_row, river_row = read_state(scenario.state_dir, "pending_editor_rows")
    assert "Return Date" not in city_row and city_row["Editor Note"] == "Ждём."
    assert river_row["Editor Status"] == "reject" and river_row["Editor Note"] == ""


# migrate-candidate-history --durable-merge-approval treats the return date as
# part of the decision, as merge-candidate-identity does.


def _watch_pair(survivor_date: str | None, retired_date: str | None) -> list[dict[str, Any]]:
    from test_issue_456_durable_id_merge import RETIRED_ID
    from test_issue_456_durable_id_merge import SURVIVOR_ID
    from test_issue_456_durable_id_merge import woman_on_fire_history

    history = woman_on_fire_history()
    for record, return_date in ((history[0], retired_date), (history[1], survivor_date)):
        assert record["candidate_id"] in {RETIRED_ID, SURVIVOR_ID}
        record["editor_status"] = "maybe_watch"
        record["editor_note"] = "Вернуться к книге."
        if return_date is not None:
            record[RETURN_DATE_FIELD] = return_date
    return history


def _seed_durable_pair(state: Path, history: list[dict[str, Any]]) -> None:
    from test_issue_456_durable_id_merge import woman_on_fire_aliases

    seed_state(state, candidate_history=history, candidate_identity_aliases=woman_on_fire_aliases())


def _bound_approval(history: list[dict[str, Any]]) -> dict[str, Any]:
    """An approval that repeats every record's decision and return date, as an operator would copy it."""
    from test_issue_456_durable_id_merge import woman_on_fire_approval

    approval = woman_on_fire_approval(history)
    for member, record in zip(approval["expected_members"], history, strict=True):
        if RETURN_DATE_FIELD in record:
            member[RETURN_DATE_FIELD] = record[RETURN_DATE_FIELD]
    return approval


def test_a_durable_merge_of_two_different_return_dates_is_a_reported_conflict(tmp_path: Path) -> None:
    from test_issue_456_durable_id_merge import woman_on_fire_aliases

    from autoscout.candidate_history_migration import emit_durable_merge_approval
    from autoscout.candidate_history_migration import migrate_candidate_history

    state = tmp_path / "state"
    history = _watch_pair("2027-03-01", "2027-05-01")
    _seed_durable_pair(state, history)
    before = state_snapshot(state)

    report, changed = migrate_candidate_history(state, durable_merge_approvals=[_bound_approval(history)])

    assert changed is False
    assert report["apply_blocked"] is True
    merge = report["durable_merges"][0]
    assert merge["status"] == "blocked"
    assert "multiple_return_dates" in merge["unsafe_editor_metadata"]
    assert sorted(merge["editor_return_date_conflicts"]) == ["2027-03-01", "2027-05-01"]
    assert sorted(decision["return_date"] for decision in merge["editor_decisions"]) == ["2027-03-01", "2027-05-01"]
    with pytest.raises(ValueError, match="multiple_return_dates"):
        emit_durable_merge_approval(history, woman_on_fire_aliases())
    with pytest.raises(ValueError, match="blocked"):
        migrate_candidate_history(state, apply=True, durable_merge_approvals=[_bound_approval(history)])
    assert state_snapshot(state) == before


def test_a_durable_merge_approval_refuses_a_return_date_changed_since_it_was_written(tmp_path: Path) -> None:
    from test_issue_456_durable_id_merge import woman_on_fire_aliases

    from autoscout.candidate_history_migration import emit_durable_merge_approval
    from autoscout.candidate_history_migration import migrate_candidate_history

    state = tmp_path / "state"
    history = _watch_pair("2027-03-01", None)
    approval = emit_durable_merge_approval(history, woman_on_fire_aliases())
    assert [member.get(RETURN_DATE_FIELD) for member in approval["expected_members"]].count("2027-03-01") == 1

    history[1][RETURN_DATE_FIELD] = "2027-04-01"
    _seed_durable_pair(state, history)
    before = state_snapshot(state)

    report, _changed = migrate_candidate_history(state, durable_merge_approvals=[approval])
    assert report["durable_merges"][0]["status"] == "stale"
    with pytest.raises(ValueError, match="blocked"):
        migrate_candidate_history(state, apply=True, durable_merge_approvals=[approval])
    assert state_snapshot(state) == before


@pytest.mark.parametrize("dated_side", [0, 1], ids=["retired_dated", "survivor_dated"])
def test_a_durable_merge_of_a_dated_and_an_undated_watch_keeps_the_date(tmp_path: Path, dated_side: int) -> None:
    from test_issue_456_durable_id_merge import woman_on_fire_aliases

    from autoscout.candidate_history_migration import emit_durable_merge_approval
    from autoscout.candidate_history_migration import migrate_candidate_history

    state = tmp_path / "state"
    dates = [None, None]
    dates[dated_side] = "2027-03-01"
    history = _watch_pair(dates[1], dates[0])
    _seed_durable_pair(state, history)
    approval = emit_durable_merge_approval(history, woman_on_fire_aliases())

    report, changed = migrate_candidate_history(state, apply=True, durable_merge_approvals=[approval])

    assert changed is True
    assert report["durable_merges"][0]["status"] == "ready"
    (merged,) = read_state(state, "candidate_history")
    assert merged["editor_status"] == "maybe_watch"
    assert merged[RETURN_DATE_FIELD] == "2027-03-01"


def test_a_durable_merge_never_keeps_a_stored_date_beside_another_status(tmp_path: Path) -> None:
    from test_issue_456_durable_id_merge import woman_on_fire_approval
    from test_issue_456_durable_id_merge import woman_on_fire_history

    from autoscout.candidate_history_migration import migrate_candidate_history

    state = tmp_path / "state"
    history = woman_on_fire_history()
    history[1][RETURN_DATE_FIELD] = "2027-03-01"  # a leftover beside the reject decision
    _seed_durable_pair(state, history)

    migrate_candidate_history(state, apply=True, durable_merge_approvals=[woman_on_fire_approval(history)])

    (merged,) = read_state(state, "candidate_history")
    assert merged["editor_status"] == "reject"
    assert RETURN_DATE_FIELD not in merged


def test_an_approval_written_before_return_dates_still_applies_to_undated_records(tmp_path: Path) -> None:
    from test_issue_456_durable_id_merge import woman_on_fire_approval

    from autoscout.candidate_history_migration import migrate_candidate_history

    state = tmp_path / "state"
    history = _watch_pair(None, None)
    _seed_durable_pair(state, history)
    approval = woman_on_fire_approval(history)
    assert all(RETURN_DATE_FIELD not in member for member in approval["expected_members"])

    report, changed = migrate_candidate_history(state, apply=True, durable_merge_approvals=[approval])

    assert changed is True
    assert report["durable_merges"][0]["status"] == "ready"
    (merged,) = read_state(state, "candidate_history")
    assert merged["editor_status"] == "maybe_watch"
    assert RETURN_DATE_FIELD not in merged

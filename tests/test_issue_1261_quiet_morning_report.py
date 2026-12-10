"""Issue #1261: a book a source leaves out asks for attention once, and the morning report names only what asks.

Every night since 10 November the morning report said «требует внимания: источники» for the same six Kirkus books.
The run now remembers, per source, the left-out books it already reported (``left_out_reported`` in the streak
record), so the same books ask for attention on the night they are first left out and never again.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from state_store_support import read_state
from state_store_support import seed_state

import autoscout.weekly_workflow as weekly_workflow
from autoscout.config import validate_config
from autoscout.doctor import EXIT_HEALTHY
from autoscout.doctor import EXIT_RECOVERABLE
from autoscout.doctor import DiagnosisClass
from autoscout.doctor import exit_code_for
from autoscout.kirkus_listing import EXCLUDED_BY_DESIGN
from autoscout.kirkus_listing import KirkusError
from autoscout.kirkus_listing import coverage_debug
from autoscout.kirkus_listing import left_out_key
from autoscout.kirkus_listing import page_data
from autoscout.kirkus_listing import parse_listing_page
from autoscout.kirkus_listing import qualifying_rows
from autoscout.kirkus_listing import validate_bundle
from autoscout.kirkus_listing import validate_declaration
from autoscout.operator_notice import run_report
from autoscout.run_health import recurring_readiness
from autoscout.run_health import run_health
from autoscout.source_failure_streaks import RUN_SUMMARY_KEY
from autoscout.source_failure_streaks import update_streaks
from autoscout.source_page_identity import incomplete_coverage_from_run
from autoscout.state_store import SQLITE_BACKEND
from autoscout.state_store import BackendSelection
from autoscout.state_store import Collection
from autoscout.state_store import open_state_store
from autoscout.weekly_workflow import WeeklyWorkflowResult
from autoscout.weekly_workflow import WorkflowOutcome
from autoscout.weekly_workflow import attention_source_problems
from autoscout.weekly_workflow import deterministic_adapters
from autoscout.weekly_workflow import run_weekly_workflow
from tests.test_issue_873_kirkus_dropped_books import _with_byline
from tests.test_issue_1125_source_failure_streaks import _collected
from tests.test_issue_1125_source_failure_streaks import _completed_output
from tests.test_issue_1125_source_failure_streaks import _diagnose
from tests.test_issue_1125_source_failure_streaks import _failed
from tests.test_kirkus_listing import BULLWHIP_URL
from tests.test_kirkus_listing import LISTING
from tests.test_kirkus_listing import SOURCE as KIRKUS_SOURCE
from tests.test_kirkus_listing import by_url
from tests.test_kirkus_listing import captured
from tests.test_kirkus_listing import collected

KIRKUS = "Kirkus Reviews Coming Soon Nonfiction"
TITLES = {
    "https://www.kirkusreviews.com/book-reviews/a/the-reddest-rose-unfolds/": "THE REDDEST ROSE UNFOLDS",
    "https://www.kirkusreviews.com/book-reviews/b/the-oracle-speaks/": "THE ORACLE SPEAKS",
    "https://www.kirkusreviews.com/book-reviews/c/awesome-black-creativity/": "AWESOME BLACK CREATIVITY",
    "https://www.kirkusreviews.com/book-reviews/d/the-mountain-is-a-mirror/": "THE MOUNTAIN IS A MIRROR",
}
URLS = list(TITLES)


def _left_out_debug(urls: list[str], **extra: Any) -> dict[str, Any]:
    """The coverage record ``kirkus_listing.coverage_debug`` writes for a run that only left out *urls*."""
    debug: dict[str, Any] = {
        "kirkus_dropped_rows": {"author_line": len(urls)},
        "left_out_titles": [TITLES[url] for url in urls],
        "left_out_keys": [left_out_key(url) for url in urls],
        "incomplete_ranking": True,
        "raw_row_count": 203,
        "expected_raw_row_count": 203 + len(urls),
        "left_out_only": True,
        "incomplete_ranking_warning": f"Kirkus left out {len(urls)} listed books (author_line {len(urls)})",
    }
    return {**debug, **extra}


def _kirkus_run(debug: dict[str, Any]) -> dict[str, Any]:
    return {"source_name": KIRKUS, "status": "precollected", "reason": "", "debug_metadata": debug}


def _cut_short_debug(urls: list[str]) -> dict[str, Any]:
    """A pass the site cut short that also left books out: ``coverage_debug`` sets no ``left_out_only``."""
    debug = _left_out_debug(urls)
    del debug["left_out_only"]
    return {**debug, "raw_row_count": 100, "expected_raw_row_count": 150}


# ── The weekly run ─────────────────────────────────────────────────────────────


class _Clock:
    def __init__(self, day: str) -> None:
        self._day = date.fromisoformat(day)

    def today(self) -> date:
        return self._day


def _night(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state_dir: Path | None,
    day: str,
    extra_run: dict[str, Any],
    capture_run: dict[str, Any] | None = None,
    late_capture_run: dict[str, Any] | None = None,
) -> tuple[WeeklyWorkflowResult, Path]:
    """One weekly fixture run on *day* whose replay ledger also holds *extra_run*, sharing *state_dir*.

    With *capture_run*, the run's own capture stage runs and its ledger also holds *capture_run*. With
    *late_capture_run*, the late Kirkus capture writes its ledger, holding only that record, as it does.
    """
    from tests.test_weekly_workflow import _write_capture_fixture
    from tests.test_weekly_workflow import _write_codex_fixture_config
    from tests.test_weekly_workflow import _write_extraction_fixture

    root = tmp_path / f"night-{len(list(tmp_path.glob('night-*')))}"
    root.mkdir()
    config = _write_codex_fixture_config(root)
    output_dir = root / "run"
    output_dir.mkdir()
    _write_capture_fixture(root, output_dir)
    adapters = deterministic_adapters()
    adapters.clock = _Clock(day)
    captured_result = adapters.capture.prepare(config, output_dir, live=False, effective_date=day)
    _write_extraction_fixture(output_dir)
    if capture_run is not None:
        # The run's capture stage captures again, and its capture ledger holds the source's capture record.
        ledger = [*captured_result.get("source_runs", []), {**capture_run, "source_check_date": day}]
        real_capture = weekly_workflow.WeeklyWorkflow._capture
        is_current = weekly_workflow._capture_is_current
        in_capture = []

        def capture_again(self: Any, run: Any) -> Any:
            in_capture.append(True)
            try:
                return real_capture(self, run)
            finally:
                in_capture.pop()

        monkeypatch.setattr(weekly_workflow.WeeklyWorkflow, "_capture", capture_again)
        monkeypatch.setattr(weekly_workflow, "_capture_is_current", lambda *a: not in_capture and is_current(*a))
        monkeypatch.setattr(adapters.capture, "prepare", lambda *a, **kw: {**captured_result, "source_runs": ledger})
    if late_capture_run is not None:

        def late_kirkus_capture(self: Any, run: Any) -> None:
            late = {"returncode": 0, "source_runs": [{**late_capture_run, "source_check_date": day}]}
            run.capture_timing["source_runs"] = late["source_runs"]
            run.log_stage("kirkus-capture", "ok", detail=late)

        monkeypatch.setattr(weekly_workflow.WeeklyWorkflow, "_join_kirkus_pass", late_kirkus_capture)
    original = weekly_workflow._run_pipeline_stage

    def pipeline_with_the_extra_source(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = original(*args, **kwargs)
        path = output_dir / "source-runs.json"
        runs = json.loads(path.read_text(encoding="utf-8"))
        path.write_text(json.dumps([*runs, {**extra_run, "source_check_date": day}]), encoding="utf-8")
        return result

    monkeypatch.setattr(weekly_workflow, "_run_pipeline_stage", pipeline_with_the_extra_source)
    result = run_weekly_workflow(config, output_dir, state_dir, adapters=adapters)
    assert result.outcome.value.startswith("completed/"), (result.failed_stage, result.log[-3:])
    return result, output_dir


def _report_body(result: WeeklyWorkflowResult, day: str) -> str:
    return run_report(result, run_date=day, kirkus_attempt=None).body


def test_the_same_left_out_books_ask_for_attention_on_the_first_night_only(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"

    first, _ = _night(tmp_path, monkeypatch, state_dir, "2026-11-27", _kirkus_run(_left_out_debug(URLS)))
    second, _ = _night(tmp_path, monkeypatch, state_dir, "2026-11-28", _kirkus_run(_left_out_debug(URLS)))

    assert first.outcome is WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED
    assert "sources" in first.attention_reasons
    assert f"{KIRKUS} (неполный охват, новых пропущенных книг: 4)" in _report_body(first, "2026-11-27")
    assert second.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION, second.attention_reasons
    body = _report_body(second, "2026-11-28")
    assert body.startswith("Ночной поиск 2026-11-28 завершён успешно.")
    assert KIRKUS not in body
    assert "Снова работают" not in body and "Сбои, пока не требующие внимания" not in body
    # The editor still sees every book left out: the problem stays, only its attention changed.
    assert any(problem.get("status") == "incomplete" for problem in second.source_problems)
    (stored,) = [r for r in read_state(state_dir, Collection.SOURCE_FAILURE_STREAKS) if r["source_name"] == KIRKUS]
    assert stored["left_out_reported"] == {left_out_key(url): "2026-11-27" for url in URLS}
    assert not any(title in json.dumps(stored) for title in TITLES.values())


def test_a_newly_left_out_book_asks_for_attention_again_and_the_report_counts_it(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    _night(tmp_path, monkeypatch, state_dir, "2026-11-27", _kirkus_run(_left_out_debug(URLS[:3])))
    _night(tmp_path, monkeypatch, state_dir, "2026-11-28", _kirkus_run(_left_out_debug(URLS[:3])))

    third, _ = _night(tmp_path, monkeypatch, state_dir, "2026-11-29", _kirkus_run(_left_out_debug(URLS)))

    assert third.outcome is WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED and "sources" in third.attention_reasons
    body = _report_body(third, "2026-11-29")
    assert "Ночной поиск 2026-11-29 завершён, но требует внимания" in body
    assert f"Источники с проблемами: {KIRKUS} (неполный охват, новых пропущенных книг: 1)." in body
    assert not any(title in body for title in TITLES.values())


def test_a_second_run_on_the_date_of_the_first_report_asks_for_attention_again(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    _night(tmp_path, monkeypatch, state_dir, "2026-11-27", _kirkus_run(_left_out_debug(URLS)))

    resumed, _ = _night(tmp_path, monkeypatch, state_dir, "2026-11-27", _kirkus_run(_left_out_debug(URLS)))

    assert resumed.outcome is WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED
    assert f"{KIRKUS} (неполный охват, новых пропущенных книг: 4)" in _report_body(resumed, "2026-11-27")


def test_a_book_that_left_the_listing_is_forgotten_and_is_new_if_it_is_left_out_again(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    _night(tmp_path, monkeypatch, state_dir, "2026-11-27", _kirkus_run(_left_out_debug(URLS)))

    fewer, _ = _night(tmp_path, monkeypatch, state_dir, "2026-11-28", _kirkus_run(_left_out_debug(URLS[1:])))
    again, _ = _night(tmp_path, monkeypatch, state_dir, "2026-11-29", _kirkus_run(_left_out_debug(URLS)))

    assert fewer.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION, fewer.attention_reasons
    assert again.outcome is WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED
    assert f"{KIRKUS} (неполный охват, новых пропущенных книг: 1)" in _report_body(again, "2026-11-29")


def test_a_kirkus_pass_cut_short_asks_for_attention_every_night(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"

    nights = [
        _night(tmp_path, monkeypatch, state_dir, day, _kirkus_run(_cut_short_debug(URLS)))[0]
        for day in ("2026-11-27", "2026-11-28")
    ]

    assert [night.outcome for night in nights] == [WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED] * 2
    assert f"{KIRKUS} (неполный охват" in _report_body(nights[1], "2026-11-28")


def test_a_ranking_page_short_of_rows_asks_for_attention_every_night(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    short = {
        "source_name": "Amazon Charts Most Read Nonfiction",
        "status": "collected",
        "reason": "",
        "debug_metadata": {"incomplete_ranking": True, "raw_row_count": 18, "expected_raw_row_count": 20},
    }

    nights = [_night(tmp_path, monkeypatch, state_dir, day, short)[0] for day in ("2026-11-27", "2026-11-28")]

    assert [night.outcome for night in nights] == [WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED] * 2
    assert "Amazon Charts Most Read Nonfiction (неполный охват)" in _report_body(nights[1], "2026-11-28")


def test_a_run_without_a_state_directory_asks_for_attention_for_every_incomplete_source(tmp_path, monkeypatch):
    for day in ("2026-11-27", "2026-11-28"):
        result, _ = _night(tmp_path, monkeypatch, None, day, _kirkus_run(_left_out_debug(URLS)))
        assert result.outcome is WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED
        assert RUN_SUMMARY_KEY not in result.run_summary


def test_without_a_streak_view_an_incomplete_problem_asks_for_attention():
    problems = [{"source_name": KIRKUS, "status": "incomplete", "reason": "short"}]
    assert attention_source_problems(problems, None) == problems


def test_a_failed_or_idle_source_keeps_the_reported_books():
    reported = update_streaks([], [_kirkus_run(_left_out_debug(URLS))], "2026-11-27").records
    failed = update_streaks(reported, [_failed(KIRKUS)], "2026-11-28").records
    idle = update_streaks(failed, [{"source_name": KIRKUS, "status": "reused"}], "2026-11-29").records
    after = update_streaks(idle, [_kirkus_run(_left_out_debug(URLS))], "2026-11-30")

    assert idle[0]["left_out_reported"] == reported[0]["left_out_reported"]
    assert after.view["left_out_books"] == [
        {"source_name": KIRKUS, "left_out_count": 4, "new_count": 0, "only_left_out": True}
    ]
    cleared = update_streaks(after.records, [_collected(KIRKUS)], "2026-12-01").records
    assert "left_out_reported" not in cleared[0]


# ── The streak record in the State Store ───────────────────────────────────────


def test_an_old_record_without_the_reported_books_is_read_and_written(tmp_path):
    old = {
        "source_name": KIRKUS,
        "consecutive_failures": 0,
        "streak_started": None,
        "last_failure_date": None,
        "last_success_date": "2026-11-26",
        "last_reason_code": "",
    }

    update = update_streaks([old], [_kirkus_run(_left_out_debug(URLS[:1]))], "2026-11-27")

    assert update.view["left_out_books"][0]["new_count"] == 1
    assert update.records[0]["left_out_reported"] == {left_out_key(URLS[0]): "2026-11-27"}
    assert update_streaks([old], [_collected(KIRKUS)], "2026-11-27").records[0] == {
        **old,
        "last_success_date": "2026-11-27",
    }


def test_both_state_store_backends_keep_the_reported_books(tmp_path):
    records = update_streaks([], [_kirkus_run(_left_out_debug(URLS))], "2026-11-27").records
    state_dir = tmp_path / "state"
    seed_state(state_dir, source_failure_streaks=records)
    assert read_state(state_dir, Collection.SOURCE_FAILURE_STREAKS) == records

    sqlite_dir = tmp_path / "sqlite-state"
    sqlite_dir.mkdir()
    selection = BackendSelection(SQLITE_BACKEND, "config", tmp_path / "databases" / "state.sqlite3")
    open_state_store(sqlite_dir, selection).replace(Collection.SOURCE_FAILURE_STREAKS, records)
    assert open_state_store(sqlite_dir, selection).read(Collection.SOURCE_FAILURE_STREAKS) == records


# ── Run-health and the doctor agree with the outcome ───────────────────────────


def _view(day: str, *nights: tuple[str, list[str]]) -> dict[str, Any]:
    records: list[dict[str, Any]] = []
    for night, urls in nights:
        records = update_streaks(records, [_kirkus_run(_left_out_debug(urls))], night).records
    return update_streaks(records, [_kirkus_run(_left_out_debug(URLS)), _collected()], day).view


def test_run_health_and_the_doctor_ask_for_attention_for_a_newly_left_out_book(tmp_path, capsys):
    view = _view("2026-11-28", ("2026-11-27", URLS[:3]))
    # The completed run of `_completed_output` is dated 2026-11-16.
    runs = [{**_kirkus_run(_left_out_debug(URLS)), "source_check_date": "2026-11-16"}, _collected()]
    problems = [{"source_name": KIRKUS, "status": "incomplete", "reason": "short"}]

    assert attention_source_problems(problems, view) == problems
    assert recurring_readiness(Path("unused"), True, 10, 0, 0, source_runs=runs, source_failure_streaks=view)[
        "attention_required"
    ]
    output = _completed_output(tmp_path, runs, view)
    report = _diagnose(tmp_path, output)
    assert report.diagnosis is DiagnosisClass.SOURCE_FAILURE and exit_code_for(report) == EXIT_RECOVERABLE
    assert report.verdict == (
        "Поиск завершён, но источник впервые пропустил книги. "
        f"Впервые пропущены книги: {KIRKUS} (новых пропущенных книг: 1). Остальные результаты доступны."
    )
    assert run_health(output, "2026-11-16") == 0
    lines = capsys.readouterr().out.splitlines()
    assert "recurring_attention_required=true" in lines
    assert f"source_newly_left_out={KIRKUS}|1" in lines


def test_run_health_and_the_doctor_call_a_night_with_only_reported_books_healthy(tmp_path, capsys):
    view = _view("2026-11-28", ("2026-11-27", URLS))
    # The completed run of `_completed_output` is dated 2026-11-16.
    runs = [{**_kirkus_run(_left_out_debug(URLS)), "source_check_date": "2026-11-16"}, _collected()]
    problems = [{"source_name": KIRKUS, "status": "incomplete", "reason": "short"}]

    assert attention_source_problems(problems, view) == []
    assert not recurring_readiness(Path("unused"), True, 10, 0, 0, source_runs=runs, source_failure_streaks=view)[
        "attention_required"
    ]
    output = _completed_output(tmp_path, runs, view)
    report = _diagnose(tmp_path, output)
    assert report.diagnosis is DiagnosisClass.HEALTHY and exit_code_for(report) == EXIT_HEALTHY
    assert report.verdict == "AutoScout в порядке — последний поиск завершён успешно, обзор доступен."
    assert run_health(output, "2026-11-16") == 0
    assert "recurring_attention_required=false" in capsys.readouterr().out.splitlines()


# ── The morning report ─────────────────────────────────────────────────────────


def test_a_widespread_failure_still_lists_the_other_failures_but_no_recovery():
    view = update_streaks(
        [
            {
                "source_name": "Recovered Source",
                "consecutive_failures": 4,
                "last_failure_date": "2026-11-27",
                "last_reason_code": "contract_violation",
            }
        ],
        [_failed("Failing 0"), _failed("Failing 1"), _failed("Failing 2"), _collected("Recovered Source")],
        "2026-11-28",
    ).view
    result = WeeklyWorkflowResult(
        outcome=WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED,
        attention_reasons=("sources",),
        source_problems=[{"source_name": f"Failing {i}", "status": "failed", "reason": "x"} for i in range(3)],
        run_summary={RUN_SUMMARY_KEY: view},
    )

    body = _report_body(result, "2026-11-28")

    assert "Не удалось собрать 3 из 4 источников этого запуска" in body
    assert "Другие сбои этого запуска: Failing 0 (" in body
    assert "Снова работают" not in body and "Сбои, пока не требующие внимания" not in body


# ── A failed Kirkus refresh never goes quiet ──────────────────────────────────


def _failed_refresh_debug(urls: list[str]) -> dict[str, Any]:
    """The capture record of a run whose Kirkus pass of the run date failed and that reads an earlier result.

    ``coverage_debug`` is handed the failed-refresh record first, so it sets no ``left_out_only``; the replay
    record of the same run cannot see the failed pass and does.
    """
    debug = _left_out_debug(urls)
    del debug["left_out_only"]
    warning = "incomplete collection: the Kirkus pre-collection pass of 2026-11-28 failed (kirkus_http)"
    return {**debug, "incomplete_ranking_warning": f"{warning}; {debug['incomplete_ranking_warning']}"}


def test_a_capture_record_of_a_failed_refresh_keeps_a_left_out_only_replay_record_from_going_quiet():
    from autoscout.source_failure_streaks import quiet_left_out_source_names

    reported = update_streaks([], [_kirkus_run(_left_out_debug(URLS))], "2026-11-27").records
    capture, replay = _kirkus_run(_failed_refresh_debug(URLS)), _kirkus_run(_left_out_debug(URLS))

    update = update_streaks(reported, [capture, replay], "2026-11-28")

    assert update.view["left_out_books"] == [
        {"source_name": KIRKUS, "left_out_count": 4, "new_count": 0, "only_left_out": False}
    ]
    assert quiet_left_out_source_names(update.view) == frozenset()
    # The memory of the reported books is read from the winning record, as before.
    (stored,) = [record for record in update.records if record["source_name"] == KIRKUS]
    assert stored["left_out_reported"] == {left_out_key(url): "2026-11-27" for url in URLS}
    # Either ledger order: a left-out-only record never quiets another record's shortfall.
    assert quiet_left_out_source_names(update_streaks(reported, [replay, capture], "2026-11-28").view) == frozenset()


def test_a_run_reading_an_earlier_kirkus_result_after_a_failed_pass_asks_for_attention(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    _night(tmp_path, monkeypatch, state_dir, "2026-11-27", _kirkus_run(_left_out_debug(URLS)))

    # The nightly pass of 2026-11-28 failed; a manual run that day has no pass problem (Kirkus is not due again)
    # and reads the result of 2026-11-27, with the same left-out books.
    later, _ = _night(
        tmp_path,
        monkeypatch,
        state_dir,
        "2026-11-28",
        _kirkus_run(_left_out_debug(URLS)),
        capture_run=_kirkus_run(_failed_refresh_debug(URLS)),
    )

    assert KIRKUS not in later.pass_problem_sources
    assert later.outcome is WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED, later.attention_reasons
    assert "sources" in later.attention_reasons
    body = _report_body(later, "2026-11-28")
    assert "Ночной поиск 2026-11-28 завершён, но требует внимания" in body
    assert f"{KIRKUS} (неполный охват)" in body


DEFERRED = {
    "source_name": KIRKUS,
    "status": "skipped",
    "reason": "Kirkus capture awaits the background pre-collection pass",
}


def _deferred_night(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_debug: dict[str, Any]
) -> tuple[WeeklyWorkflowResult, list[dict[str, Any]]]:
    """A run whose main capture deferred Kirkus and whose late capture wrote *late_debug*, the night after the
    same books were reported. Its replay record is left-out-only, with no new books, and it has no pass problem.
    """
    state_dir = tmp_path / "state"
    _night(tmp_path, monkeypatch, state_dir, "2026-11-27", _kirkus_run(_left_out_debug(URLS)))
    later, output_dir = _night(
        tmp_path,
        monkeypatch,
        state_dir,
        "2026-11-28",
        _kirkus_run(_left_out_debug(URLS)),
        capture_run=DEFERRED,
        late_capture_run=_kirkus_run(late_debug),
    )
    assert KIRKUS not in later.pass_problem_sources
    left_out = json.loads((output_dir / "run-summary.json").read_text())[RUN_SUMMARY_KEY]["left_out_books"]
    return later, left_out


def test_a_failed_refresh_the_late_kirkus_capture_wrote_asks_for_attention(tmp_path, monkeypatch):
    later, left_out = _deferred_night(tmp_path, monkeypatch, _failed_refresh_debug(URLS))

    assert left_out == [{"source_name": KIRKUS, "left_out_count": 4, "new_count": 0, "only_left_out": False}]
    assert later.outcome is WorkflowOutcome.COMPLETED_ATTENTION_REQUIRED, later.attention_reasons
    assert f"{KIRKUS} (неполный охват)" in _report_body(later, "2026-11-28")


def test_a_late_kirkus_capture_that_only_left_books_out_stays_quiet(tmp_path, monkeypatch):
    later, left_out = _deferred_night(tmp_path, monkeypatch, _left_out_debug(URLS))

    assert left_out == [{"source_name": KIRKUS, "left_out_count": 4, "new_count": 0, "only_left_out": True}]
    assert later.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION, later.attention_reasons


class _StreakRun:
    """The part of a weekly run's context ``_attempted_source_runs`` reads."""

    def __init__(self, output_dir: Path, log: list[dict[str, Any]]) -> None:
        self.output_dir = output_dir
        self.log = log
        self.capture_timing: dict[str, Any] = {"source_runs": []}
        self.operational_source_problems: list[dict[str, str]] = []
        self.pass_problem_names: set[str] = set()


def _stage(stage: str, operation_id: str, source_runs: list[dict[str, Any]] | None) -> dict[str, Any]:
    detail = {"source_runs": source_runs} if source_runs is not None else {"status": "worklist_matches_current_run"}
    return {"stage": stage, "status": "ok", "operation_id": operation_id, "detail": detail}


def test_the_late_kirkus_capture_records_leave_the_counts_and_streaks_unchanged(tmp_path):
    from autoscout.weekly_workflow import _attempted_source_runs

    others = [_failed(f"Source {index}") for index in range(4)]
    late = _kirkus_run(_failed_refresh_debug(URLS))
    replay = [_kirkus_run(_left_out_debug(URLS)), *others]

    def nights(with_late: bool) -> dict[str, Any]:
        records: list[dict[str, Any]] = []
        for day in ("2026-11-26", "2026-11-27", "2026-11-28"):
            log = [_stage("capture", day, [DEFERRED, *others])]
            if with_late:
                log.append(_stage("kirkus-capture", day, [late]))
            (tmp_path / "workflow-log.json").write_text(json.dumps(log), encoding="utf-8")
            update = update_streaks(records, _attempted_source_runs(_StreakRun(tmp_path, log), replay, day), day, 3)
            records = update.records
        return {"view": update.view, "records": {record["source_name"]: record for record in records}}

    without, with_late = nights(False), nights(True)

    for key in ("attempted", "failed_attempts", "widespread"):
        assert with_late["view"][key] == without["view"][key]
    assert with_late["view"]["widespread"] is True
    assert with_late["records"]["Source 0"]["consecutive_failures"] == 3
    assert with_late["records"] == without["records"]
    # Only the quiet rule reads the late record.
    assert [entry["only_left_out"] for entry in with_late["view"]["left_out_books"]] == [False]
    assert [entry["only_left_out"] for entry in without["view"]["left_out_books"]] == [True]


def test_the_late_kirkus_capture_is_read_from_this_operation_on_a_resume_or_from_the_run(tmp_path):
    from autoscout.weekly_workflow import _attempted_source_runs

    late = _kirkus_run(_failed_refresh_debug(URLS))
    log = [
        _stage("kirkus-capture", "earlier-operation", [_kirkus_run(_left_out_debug(URLS))]),
        _stage("capture", "op", [DEFERRED]),
        # The late capture ran in an earlier invocation of this operation; the resumed one found it current.
        _stage("kirkus-capture", "op", [late]),
        _stage("kirkus-capture", "op", None),
    ]
    replay = [_kirkus_run(_left_out_debug(URLS))]
    from_memory = _attempted_source_runs(_StreakRun(tmp_path, log), replay, "op")
    (tmp_path / "workflow-log.json").write_text(json.dumps(log), encoding="utf-8")
    from_log = _attempted_source_runs(_StreakRun(tmp_path, []), replay, "op")

    for attempts in (from_memory, from_log):
        assert late in attempts and attempts.count(replay[0]) == 2
        assert update_streaks([], attempts, "2026-11-28").view["left_out_books"][0]["only_left_out"] is False


def _kirkus_ledgers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *passes: tuple[date, tuple[str, ...]]):
    """The real capture and replay coverage records of one Kirkus run after *passes* (date, refused URLs)."""
    from autoscout.kirkus_precollection import weekly_stage
    from autoscout.source_collectors import live_agent_extraction_inputs
    from autoscout.source_collectors.agent_extraction import configured_agent_extraction_inputs
    from tests.test_kirkus_listing import REFERENCE
    from tests.test_kirkus_listing import _pass_config
    from tests.test_kirkus_listing import site

    config = _pass_config(
        tmp_path,
        seen_guids_file="../state/kirkus-seen-items.json",
        capture_live_response_file="../captures/kirkus.json",
    )
    source = {**json.loads(config.read_text())["sources"][0], "enable_live": True}
    for day, refused in passes:
        fetch, _, _ = site(refuse=refused)
        weekly_stage(config, tmp_path / "run", day, fetch=fetch, pause=lambda seconds: None)
    monkeypatch.setattr(
        "autoscout.source_collectors.live_agent_extraction_response", lambda *args: ({"entries": []}, {})
    )
    page, _, capture = live_agent_extraction_inputs(config, tmp_path, source, run_date=REFERENCE.isoformat())
    # Replay reads the page the capture retained, as the pipeline does.
    (tmp_path / "captures" / "extraction.json").write_text('{"entries": []}', encoding="utf-8")
    replay_source = {
        **source,
        "source_page_fixture_file": "../captures/kirkus.json",
        "extraction_response_file": "../captures/extraction.json",
    }
    _, _, replay = configured_agent_extraction_inputs(config, replay_source)
    return page, capture, replay


def test_the_real_capture_and_replay_carry_the_left_out_keys_unchanged(tmp_path, monkeypatch):
    from autoscout.kirkus_listing import EVIDENCE_FIELD
    from autoscout.kirkus_listing import left_out_keys as listing_left_out_keys
    from autoscout.source_failure_streaks import left_out_keys
    from tests.test_kirkus_listing import REFERENCE

    page, capture, replay = _kirkus_ledgers(tmp_path, monkeypatch, (REFERENCE, ()))

    expected = listing_left_out_keys(page[EVIDENCE_FIELD], KIRKUS_SOURCE)
    assert expected
    for debug in (capture, replay):
        assert debug["left_out_keys"] == expected and debug["left_out_only"] is True
        assert left_out_keys(_kirkus_run(debug)) == expected


def test_the_real_ledgers_of_a_failed_refresh_disagree_and_the_run_is_not_quiet(tmp_path, monkeypatch):
    from autoscout.source_failure_streaks import left_out_keys
    from autoscout.source_failure_streaks import quiet_left_out_source_names
    from tests.test_kirkus_listing import REFERENCE
    from tests.test_kirkus_listing import listing_page_url

    _, capture, replay = _kirkus_ledgers(
        tmp_path, monkeypatch, (date(2026, 10, 6), ()), (REFERENCE, (listing_page_url(1),))
    )

    # Capture knows the pass of the run date failed; replay reads only the retained page.
    assert capture["incomplete_ranking"] is True and "left_out_only" not in capture
    assert "the Kirkus pre-collection pass of 2026-10-13 failed" in capture["incomplete_ranking_warning"]
    assert replay["left_out_only"] is True
    assert left_out_keys(_kirkus_run(capture)) == left_out_keys(_kirkus_run(replay)) != []
    reported = update_streaks([], [_kirkus_run(replay)], "2026-10-06").records
    view = update_streaks(reported, [_kirkus_run(capture), _kirkus_run(replay)], "2026-10-13").view
    assert quiet_left_out_source_names(view) == frozenset()


def test_the_real_ledgers_of_a_pass_cut_short_both_report_it_and_it_is_never_quiet(tmp_path, monkeypatch):
    from autoscout.source_failure_streaks import quiet_left_out_source_names
    from tests.test_kirkus_listing import LISTED
    from tests.test_kirkus_listing import REFERENCE

    _, capture, replay = _kirkus_ledgers(tmp_path, monkeypatch, (REFERENCE, (LISTED[4]["review_url"],)))

    assert capture["kirkus_stop_reason"] == "kirkus_http"
    for debug in (capture, replay):
        assert debug["incomplete_ranking"] is True and "left_out_only" not in debug
        assert "stopped before its end (kirkus_http)" in debug["incomplete_ranking_warning"]
    reported = update_streaks([], [_kirkus_run(replay)], "2026-10-12").records
    for runs in ([_kirkus_run(replay)], [_kirkus_run(capture), _kirkus_run(replay)]):
        assert quiet_left_out_source_names(update_streaks(reported, runs, "2026-10-13").view) == frozenset()


# ── Kirkus: the coverage record, excluded genre labels, bylines ───────────────


def test_the_coverage_record_carries_an_uncapped_key_per_left_out_book_and_marks_left_out_only():
    bundle = captured(listing=_with_byline('with <a href="/author/a/"> Ann Author </a>'))
    debug = coverage_debug(page_data(bundle, KIRKUS_SOURCE), KIRKUS_SOURCE)

    assert debug["left_out_only"] is True
    assert len(debug["left_out_keys"]) == 2 == len(debug["left_out_titles"])
    assert left_out_key(BULLWHIP_URL) in debug["left_out_keys"]
    assert all(len(key) == 16 and int(key, 16) >= 0 for key in debug["left_out_keys"])


def test_a_pass_cut_short_is_never_marked_left_out_only():
    bundle = captured(listing=_with_byline('with <a href="/author/a/"> Ann Author </a>'))
    bundle["collection"]["stop_reason"] = "kirkus_http"
    debug = coverage_debug(page_data(bundle, KIRKUS_SOURCE), KIRKUS_SOURCE)

    assert debug["incomplete_ranking"] is True and "left_out_only" not in debug
    assert len(debug["left_out_keys"]) == 2


def test_the_keys_are_not_capped_like_the_titles(monkeypatch):
    import autoscout.kirkus_listing as kirkus

    monkeypatch.setattr(kirkus, "MAX_LEFT_OUT_TITLES", 1)
    bundle = captured(listing=_with_byline('with <a href="/author/a/"> Ann Author </a>'))
    debug = coverage_debug(page_data(bundle, KIRKUS_SOURCE), KIRKUS_SOURCE)

    assert len(debug["left_out_titles"]) == 1 and len(debug["left_out_keys"]) == 2


HISTORY_ONLY = {**KIRKUS_SOURCE, "kirkus_genre_labels": ["NONFICTION", "BIOGRAPHY & MEMOIR", "BUSINESS"]}
# The accepted labels as the portfolio declares them, and the label the issue names excluded.
ACCEPTED = ["NONFICTION", "BIOGRAPHY & MEMOIR", "HISTORY", "BUSINESS", "CURRENT EVENTS & SOCIAL ISSUES"]
GRAPHIC = {
    **KIRKUS_SOURCE,
    "kirkus_genre_labels": ACCEPTED,
    "kirkus_excluded_genre_labels": ["GRAPHIC NOVELS & COMICS"],
}
HISTORY_CARD = """<a href="/discover-books/history" class="card-title">
                                HISTORY
                            </a>"""
# The card of A STATE OF CHANGE relabelled as the page writes the excluded label.
GRAPHIC_LISTING = {
    **LISTING,
    1: LISTING[1].replace(
        HISTORY_CARD,
        """<a href="/discover-books/graphic-novels-comics" class="card-title">
                                GRAPHIC NOVELS &amp; COMICS
                            </a>""",
    ),
}


def test_the_relabelled_card_reads_as_the_excluded_label():
    assert LISTING[1].count(HISTORY_CARD) == 1
    labels = {row["review_url"]: row["genre_label"] for row in parse_listing_page(GRAPHIC_LISTING[1])}
    assert list(labels.values()).count("GRAPHIC NOVELS & COMICS") == 1


@pytest.mark.parametrize(
    "declared", ["GRAPHIC NOVELS & COMICS", "graphic novels & comics"], ids=["as-declared", "case"]
)
def test_a_book_whose_label_is_excluded_by_design_is_counted_but_never_a_shortfall(declared):
    source = {**GRAPHIC, "kirkus_excluded_genre_labels": [declared]}
    bundle = captured(source=source, listing=GRAPHIC_LISTING)
    bundle["collection"]["rows"] = [row for row in bundle["collection"]["rows"] if row["rejection"] != "missing_isbn"]

    debug = coverage_debug(page_data(bundle, source), source)

    assert "excluded_genre_label" in EXCLUDED_BY_DESIGN
    assert debug["kirkus_dropped_rows"]["excluded_genre_label"] == 1
    assert "incomplete_ranking" not in debug and "left_out_titles" not in debug and "left_out_keys" not in debug
    assert (
        incomplete_coverage_from_run({"source_name": KIRKUS, "status": "precollected", "debug_metadata": debug}) is None
    )


@pytest.mark.parametrize(
    ("source", "label"),
    [(GRAPHIC, " History "), ({**GRAPHIC, "kirkus_genre_labels": ["NONFICTION"]}, " History ")],
    ids=["accepted", "undeclared"],
)
def test_every_listed_book_is_either_given_to_the_extractor_or_counted(source, label):
    from autoscout.kirkus_listing import dropped_row_counts

    bundle = captured(source=source)
    for row in bundle["collection"]["rows"]:
        if row["genre_label"] == "HISTORY":
            row["genre_label"] = label

    given = qualifying_rows(validate_bundle(bundle, source), source)

    assert len(given) + sum(dropped_row_counts(bundle, source).values()) == len(bundle["collection"]["rows"])


def test_a_label_neither_accepted_nor_excluded_is_still_a_shortfall():
    bundle = captured()
    bundle["collection"]["rows"] = [row for row in bundle["collection"]["rows"] if row["rejection"] != "missing_isbn"]

    debug = coverage_debug(page_data(bundle, HISTORY_ONLY), HISTORY_ONLY)

    assert debug["kirkus_dropped_rows"]["undeclared_genre_label"] >= 1
    assert debug["incomplete_ranking"] is True and debug["left_out_only"] is True


def test_a_card_whose_label_is_excluded_is_never_opened():
    plain_source = {**GRAPHIC}
    del plain_source["kirkus_excluded_genre_labels"]
    plain, plain_requests, _ = collected(source=plain_source, listing=GRAPHIC_LISTING)
    spared, spared_requests, _ = collected(source=GRAPHIC, listing=GRAPHIC_LISTING)

    excluded = [row for row in spared["rows"] if row["rejection"] == "excluded_genre_label"]
    assert excluded and all(row["page_fetched_date"] == "" and row["detail"] is None for row in excluded)
    assert all(row["review_url"] not in spared_requests for row in excluded)
    assert len(spared_requests) == len(plain_requests) - len(excluded)
    assert {url for url, row in by_url(plain).items() if row["genre_label"] == "GRAPHIC NOVELS & COMICS"} == {
        row["review_url"] for row in excluded
    }


@pytest.mark.parametrize(
    "change",
    [
        {"kirkus_excluded_genre_labels": "HISTORY"},
        {"kirkus_excluded_genre_labels": ["HISTORY", " "]},
        {"kirkus_excluded_genre_labels": [3]},
        {"kirkus_excluded_genre_labels": ["nonfiction"]},
    ],
    ids=["not-a-list", "blank-label", "not-a-string", "both-lists"],
)
def test_an_invalid_excluded_label_declaration_fails_validation(change):
    with pytest.raises(KirkusError) as error:
        validate_declaration({**KIRKUS_SOURCE, **change})
    assert error.value.reason_code == "kirkus_declaration"


def test_the_portfolio_config_excludes_graphic_novels_and_validates():
    config_path = Path(__file__).parents[1] / "configs/current-weekly-portfolio.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    (kirkus,) = [source for source in config["sources"] if source.get("contract_family") == "kirkus-coming-soon"]

    assert kirkus["kirkus_excluded_genre_labels"] == ["GRAPHIC NOVELS & COMICS"]
    validate_declaration(kirkus)
    assert validate_config(config) == []


def _authors(byline: str) -> list[str]:
    from tests.test_issue_873_kirkus_dropped_books import _bullwhip

    row = _bullwhip(_with_byline(byline))
    return row["authors"] if row["rejection"] == "" else []


@pytest.mark.parametrize(
    ("byline", "authors"),
    [
        # Read from the review page of THE MOUNTAIN IS A MIRROR (#1261).
        (
            'by <a href="/author/richard-dryden/"> Richard Dryden </a> &amp; illustrated by '
            '<a href="/author/dave-kaleta/"> Dave Kaleta </a>',
            ["Richard Dryden"],
        ),
        # Read from the review page of AWESOME BLACK CREATIVITY: the same author link twice (#1261).
        (
            'by <a href="/author/lynn-k-hall/"> Lynn K. Hall </a><a href="/author/lynn-k-hall/"> Lynn K. Hall </a>',
            ["Lynn K. Hall"],
        ),
        (
            'by\n<a href="/author/lynn-k-hall/">\nLynn K. Hall\n</a>\n<a href="/author/lynn-k-hall/">\nLynn K. Hall\n</a>',
            ["Lynn K. Hall"],
        ),
        ('by <a href="/a/"> Ann Author </a> &amp; <a href="/b/"> Bob Writer </a>', ["Ann Author", "Bob Writer"]),
        (
            'by <a href="/a/"> Ann Author </a>, <a href="/b/"> Bob Writer </a> &amp; <a href="/c/"> Cy Third </a>',
            ["Ann Author", "Bob Writer", "Cy Third"],
        ),
        ('by <a href="/a/"> Ann Author </a> with <a href="/b/"> Bob Writer </a>', ["Ann Author"]),
        ('by <a href="/a/"> Ann Author </a> illustrated by <a href="/b/"> Bob Writer </a>', ["Ann Author"]),
        # Two different names with nothing between them name no primary author.
        ('by <a href="/a/"> Ann Author </a><a href="/b/"> Bob Writer </a>', []),
        ('by <a href="/a/"> Ann Author </a> &amp; <a href="/b/"> Bob Writer </a><a href="/c/"> Cy Third </a>', []),
    ],
    ids=[
        "ampersand-role",
        "repeated-link",
        "repeated-link-spaced",
        "a-and-b",
        "a-b-and-c",
        "with",
        "illustrated",
        "two-names",
        "two-names-after-and",
    ],
)
def test_the_bylines_kirkus_prints(byline, authors):
    assert _authors(byline) == authors


def test_both_new_bylines_yield_a_validated_row_with_the_first_author():
    for byline, author in (
        (
            'by <a href="/r/"> Richard Dryden </a> &amp; illustrated by <a href="/d/"> Dave Kaleta </a>',
            "Richard Dryden",
        ),
        ('by <a href="/l/"> Lynn K. Hall </a><a href="/l/"> Lynn K. Hall </a>', "Lynn K. Hall"),
    ):
        bundle = captured(listing=_with_byline(byline))
        rows = {row["evidence_url"]: row for row in validate_bundle(bundle, KIRKUS_SOURCE)}
        assert rows[BULLWHIP_URL]["primary_authors"] == [author]

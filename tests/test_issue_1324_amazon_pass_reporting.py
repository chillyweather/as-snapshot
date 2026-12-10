"""The Amazon lists in the weekly completion, the morning report and the doctor (#1324, parent #1317).

Every history is built through the list pass with injected dates, capture
clock and page-fetch function, from the recorded pages of #1319, at most four
requests a pass; nothing is requested from Amazon. The completion is read
from the offline fixture weekly run, its clock on the date each test names;
the morning report from the scheduled run command with a stand-in workflow
and a recording transport; the doctor from its read-only diagnosis.
"""

from __future__ import annotations

import json
import types
from collections.abc import Callable
from datetime import UTC
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from test_issue_640_description_adjudication_stage import _write_capture_fixture
from test_issue_640_description_adjudication_stage import _write_codex_fixture_config
from test_issue_640_description_adjudication_stage import _write_extraction_fixture

from autoscout import amazon_list_stage
from autoscout import weekly_workflow
from autoscout.amazon_list_history import HISTORY_DIR_ENV
from autoscout.amazon_list_history import HISTORY_FILENAME
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_pass import run_pass
from autoscout.amazon_list_reporting import SOURCE_NAME
from autoscout.amazon_list_stage import REPORT_FILENAME
from autoscout.amazon_list_stage import ProductionAmazonListStage
from autoscout.doctor import EXIT_HEALTHY
from autoscout.doctor import DiagnosisClass
from autoscout.doctor import DoctorSeams
from autoscout.doctor import diagnose
from autoscout.doctor import exit_code_for
from autoscout.doctor import render_json_report
from autoscout.doctor import render_russian
from autoscout.russian_workflow import render_workflow_result
from autoscout.state_store import Collection
from autoscout.weekly_workflow import WeeklyWorkflowResult
from autoscout.weekly_workflow import WorkflowOutcome
from autoscout.weekly_workflow import deterministic_adapters
from autoscout.weekly_workflow import run_weekly_workflow
from tests.state_store_support import read_state
from tests.state_store_support import seed_state
from tests.test_issue_1319_amazon_list_pass import BOT_CHECK
from tests.test_issue_1319_amazon_list_pass import PAGE_1
from tests.test_issue_1319_amazon_list_pass import PAGE_2
from tests.test_issue_1319_amazon_list_pass import Site
from tests.test_issue_1319_amazon_list_pass import _list
from tests.test_issue_1319_amazon_list_pass import _raw_settings
from tests.test_issue_1319_amazon_list_pass import _settings

# Two lists read on Wednesdays, one on Fridays.
HISTORY_LIST = {**_list("history", 9, "wednesday"), "display_name": "History"}
SCIENCE_LIST = {**_list("science-math", 75, "wednesday"), "display_name": "Science & Math"}
SELF_HELP_LIST = {**_list("self-help", 4736, "friday"), "display_name": "Self-Help"}
LISTS = (HISTORY_LIST, SCIENCE_LIST, SELF_HELP_LIST)

WEDNESDAY = date(2026, 7, 8)
THURSDAY = date(2026, 7, 9)
FRIDAY = date(2026, 7, 10)
SATURDAY = date(2026, 7, 11)
SUNDAY = date(2026, 7, 12)
MONDAY = date(2026, 7, 13)

OPERATOR_CODE = "amazon_"


# --- The history --------------------------------------------------------------------------


def _pages(
    *listings: dict[str, Any], refused: str = "", broken: str = "", lists: tuple[dict[str, Any], ...] = LISTS
) -> Site:
    """The recorded pages for each listing of *lists*.

    *refused* names the listing whose first page is the bot check, *broken* one whose first page is a
    redirect (``amazon_http``, never retried).
    """
    site = Site(_settings(*lists))
    for listing in listings:
        if listing["list_id"] == refused:
            site.serve(listing["list_id"], BOT_CHECK, BOT_CHECK)
        elif listing["list_id"] == broken:
            site.serve(listing["list_id"], {"status": 301, "body": ""})
        else:
            site.serve(listing["list_id"], PAGE_1, PAGE_2)
    return site


def _night(
    history: AmazonListHistory,
    day: date,
    fetch: Callable[..., Any],
    *,
    lists: tuple[dict[str, Any], ...] = LISTS,
    scheduled: bool = True,
) -> None:
    """One pass on *day*, scheduled by default (the lists of its weekday), at most two, at most four requests."""
    captured = datetime(day.year, day.month, day.day, 21, 40, 5, tzinfo=UTC)
    calls = getattr(fetch, "calls", None)
    run_pass(
        _settings(*lists),
        history,
        today=day,
        now=lambda: captured,
        fetch=fetch,
        pause=lambda _: None,
        scheduled=scheduled,
    )
    if calls is not None:
        assert len(calls) <= 4


def _history_file(tmp_path: Path) -> Path:
    return tmp_path / "amazon" / HISTORY_FILENAME


def _week(tmp_path: Path, *, refused: str = "") -> Path:
    """Wednesday's two lists and Friday's one through the pass; *refused* names a list whose page is refused."""
    path = _history_file(tmp_path)
    history = AmazonListHistory(path)
    _night(history, WEDNESDAY, _pages(HISTORY_LIST, SCIENCE_LIST, refused=refused))
    _night(history, FRIDAY, _pages(SELF_HELP_LIST, refused=refused))
    return path


def _config(tmp_path: Path, name: str = "amazon-best-sellers.json", lists: tuple[dict[str, Any], ...] = LISTS) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(_raw_settings(*lists)), encoding="utf-8")
    return path


# --- The fixture run ----------------------------------------------------------------------


class _Clock:
    def __init__(self, day: date) -> None:
        self._day = day

    def today(self) -> date:
        return self._day


def _run(
    tmp_path: Path, day: date, history_file: Path, state_dir: Path | None = None, *, config: Path | None = None
) -> Any:
    """The offline fixture weekly run on *day*, the Amazon stage reading *history_file* and the test's lists.

    *state_dir* carries the State Store from one run to the next; by default the run has its own. *config* is
    the list configuration, by default the test's lists.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = config or _config(tmp_path)
    stage = ProductionAmazonListStage(history_file=lambda: history_file, config_file=lambda: config)
    config_path = _write_codex_fixture_config(tmp_path)
    output_dir = tmp_path / "run"
    output_dir.mkdir(exist_ok=True)
    state_dir = state_dir or tmp_path / "state"
    seed_state(state_dir, candidate_history=[])
    _write_capture_fixture(tmp_path, output_dir)
    adapters = deterministic_adapters()
    adapters.amazon_lists = stage
    adapters.clock = _Clock(day)
    adapters.capture.prepare(config_path, output_dir, live=False)
    _write_extraction_fixture(output_dir)
    return run_weekly_workflow(config_path, output_dir, state_dir, adapters=adapters)


def _named(result: Any) -> bool:
    return any(problem.get("source_name") == SOURCE_NAME for problem in result.source_problems)


def _editor_text(result: Any) -> str:
    return render_workflow_result(result)


def _assert_clean(text: str, *paths: Path) -> None:
    """Editor-facing text: the source's name, never a reason code or a path."""
    assert OPERATOR_CODE not in text
    assert HISTORY_FILENAME not in text
    for path in paths:
        assert str(path) not in text


# --- The weekly completion ----------------------------------------------------------------


def test_a_list_refused_on_its_night_is_named_in_the_completion_without_codes_or_paths(tmp_path: Path) -> None:
    history_file = _week(tmp_path / "history", refused="self-help")

    result = _run(tmp_path / "friday", FRIDAY, history_file)

    assert _named(result)
    text = _editor_text(result)
    assert f"не удалось проверить: {SOURCE_NAME}" in text
    _assert_clean(text, history_file, tmp_path)
    # Counted like a source: one failed night is listed but asks for nothing yet.
    assert result.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION


@pytest.mark.parametrize("day", [FRIDAY, SATURDAY, SUNDAY, MONDAY], ids=["friday", "saturday", "sunday", "monday"])
def test_no_problem_is_named_when_every_list_has_its_snapshot_of_this_week(tmp_path: Path, day: date) -> None:
    history_file = _week(tmp_path / "history")

    result = _run(tmp_path / "run-day", day, history_file)

    assert not _named(result)
    assert SOURCE_NAME not in _editor_text(result)
    artifact = json.loads((tmp_path / "run-day" / "run" / REPORT_FILENAME).read_text(encoding="utf-8"))
    assert artifact["lists"]["missing"] == []


def test_a_failed_night_counts_one_attempt_and_the_idle_days_after_it_keep_the_count(tmp_path: Path) -> None:
    history_file = _week(tmp_path / "history", refused="self-help")
    state_dir = tmp_path / "state"

    counts = []
    for day in (FRIDAY, SATURDAY, SUNDAY, MONDAY):
        result = _run(tmp_path / day.isoformat(), day, history_file, state_dir)
        # Named every day the list is missing, and listed without asking for attention.
        assert _named(result)
        assert result.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION
        named = "не удалось проверить" if day == FRIDAY else "пропущено"
        assert f"{named}: {SOURCE_NAME}" in _editor_text(result)
        (streak,) = [
            item
            for item in read_state(state_dir, Collection.SOURCE_FAILURE_STREAKS)
            if item["source_name"] == SOURCE_NAME
        ]
        counts.append((streak["consecutive_failures"], streak["last_failure_date"]))

    # Only Friday had a pass due; no pass ran on Saturday, Sunday or Monday.
    assert counts == [(1, "2026-07-10")] * 4


TUESDAY = date(2026, 7, 7)
# One list a night from Tuesday to Friday.
DAILY_LISTS = (
    {**_list("tuesday-list", 21, "tuesday"), "display_name": "Tuesday"},
    {**_list("wednesday-list", 22, "wednesday"), "display_name": "Wednesday"},
    {**_list("thursday-list", 23, "thursday"), "display_name": "Thursday"},
    {**_list("friday-list", 24, "friday"), "display_name": "Friday"},
)


def _streak(state_dir: Path) -> tuple[int, str | None, str | None]:
    (streak,) = [
        item for item in read_state(state_dir, Collection.SOURCE_FAILURE_STREAKS) if item["source_name"] == SOURCE_NAME
    ]
    return streak["consecutive_failures"], streak.get("last_failure_date"), streak.get("last_success_date")


def test_a_night_that_stores_its_own_lists_resets_the_streak_while_an_older_list_is_still_missing(
    tmp_path: Path,
) -> None:
    history_file = _history_file(tmp_path / "history")
    history = AmazonListHistory(history_file)
    config = _config(tmp_path, "daily-lists.json", DAILY_LISTS)
    state_dir = tmp_path / "state"

    seen = []
    for day, outcome in ((TUESDAY, "refused"), (WEDNESDAY, "stored"), (THURSDAY, "refused"), (FRIDAY, "stored")):
        (listing,) = [item for item in DAILY_LISTS if item["weekday"] == day.strftime("%A").lower()]
        refused = listing["list_id"] if outcome == "refused" else ""
        _night(history, day, _pages(listing, refused=refused, lists=DAILY_LISTS), lists=DAILY_LISTS)
        result = _run(tmp_path / day.isoformat(), day, history_file, state_dir, config=config)
        # Tuesday's list stays missing all week, so the lists are named every day; a stored night is only skipped.
        named = "не удалось проверить" if outcome == "refused" else "пропущено"
        assert f"{named}: {SOURCE_NAME}" in _editor_text(result)
        # Below the streak threshold every day, a collected night too: listed, asking for nothing.
        assert result.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION
        seen.append(_streak(state_dir))

    # Each night counts on its own: a failure, then a collection that resets the streak, never two in a row.
    assert seen == [
        (1, "2026-07-07", None),
        (0, "2026-07-07", "2026-07-08"),
        (1, "2026-07-09", "2026-07-08"),
        (0, "2026-07-09", "2026-07-10"),
    ]


def test_a_list_configuration_that_cannot_be_read_counts_as_failed_every_day_also_without_a_history(
    tmp_path: Path,
) -> None:
    history_file = _history_file(tmp_path / "nowhere")
    config = tmp_path / "broken-lists.json"
    config.write_text("{", encoding="utf-8")
    state_dir = tmp_path / "state"

    seen = []
    for day in (SUNDAY, MONDAY):
        result = _run(tmp_path / day.isoformat(), day, history_file, state_dir, config=config)
        assert f"не удалось проверить: {SOURCE_NAME}" in _editor_text(result)
        _assert_clean(_editor_text(result), history_file, config, tmp_path)
        detail = json.loads((tmp_path / day.isoformat() / "run" / REPORT_FILENAME).read_text(encoding="utf-8"))
        # Both reasons are kept: the history's and the configuration's.
        assert (detail["status"], detail["reason_code"], detail["config_reason_code"]) == (
            "skipped",
            "amazon_history_missing",
            "amazon_config_invalid",
        )
        seen.append(_streak(state_dir)[:2])

    # No weekday is known without the configuration, and the scheduled pass fails on it too: every day fails.
    assert seen == [(1, "2026-07-12"), (2, "2026-07-13")]


def test_a_missing_history_file_counts_every_list_as_missing(tmp_path: Path) -> None:
    history_file = _history_file(tmp_path / "nowhere")

    result = _run(tmp_path / "monday", MONDAY, history_file)

    assert _named(result)
    _assert_clean(_editor_text(result), history_file, tmp_path)
    assert not history_file.parent.exists()


def test_a_pass_still_running_when_the_scan_reads_the_history_counts_its_unfinished_lists_as_missing(
    tmp_path: Path,
) -> None:
    history_file = _history_file(tmp_path / "history")
    history = AmazonListHistory(history_file)
    # Friday's list is current for a Wednesday scan: its due date is 2026-07-03.
    _night(history, date(2026, 7, 3), _pages(SELF_HELP_LIST))
    site = _pages(HISTORY_LIST, SCIENCE_LIST)
    science_first_page = _settings(*LISTS).page_url(_settings(*LISTS).lists[1], 1)
    scans: list[Any] = []

    def fetch(url: str, allowance_seconds: float | None = None) -> Any:
        if url == science_first_page and not scans:
            # The History list is stored; Science & Math is being read when the scan starts.
            scans.append(_run(tmp_path / "scan", WEDNESDAY, history_file))
        return site(url, allowance_seconds)

    fetch.calls = site.calls  # type: ignore[attr-defined]
    _night(history, WEDNESDAY, fetch)

    (result,) = scans
    artifact = json.loads((tmp_path / "scan" / "run" / REPORT_FILENAME).read_text(encoding="utf-8"))
    assert [item["list_id"] for item in artifact["lists"]["current"]] == ["history", "self-help"]
    assert [item["list_id"] for item in artifact["lists"]["missing"]] == ["science-math"]
    assert _named(result)
    _assert_clean(_editor_text(result), history_file, tmp_path)
    # The pass itself went on and stored the list the scan counted as missing.
    assert history.list_status("amazon.com", "science-math").last_good_snapshot == WEDNESDAY


# --- The morning report -------------------------------------------------------------------


class _Transport:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def __call__(self, subject: str, body: str) -> None:
        self.sent.append((subject, body))


def _morning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, day: date) -> list[str]:
    """The morning report of a clean scheduled run on *day*, read from this machine's history and the test's lists."""
    import autoscout.cli.weekly as cli
    from autoscout import kirkus_precollection

    config = _config(tmp_path, "lists.json")
    monkeypatch.setenv(HISTORY_DIR_ENV, str(_history_file(tmp_path).parent))
    monkeypatch.setattr(amazon_list_stage, "default_config_file", lambda: config)
    monkeypatch.setattr(weekly_workflow, "weekly_adapters", lambda *args, **kwargs: types.SimpleNamespace())
    monkeypatch.setattr(kirkus_precollection, "last_attempt", lambda config_path: None)
    result = WeeklyWorkflowResult(outcome=WorkflowOutcome.COMPLETED_NO_ATTENTION, delta_counts={"new": 1})
    monkeypatch.setattr(cli, "run_weekly_workflow", lambda *args, **kwargs: result)
    transport = _Transport()
    cli._run_weekly_command(
        Path("config.json"), Path("out"), run_date=day.isoformat(), scheduled=True, report_transport=transport
    )
    ((_subject, body),) = transport.sent
    return body.splitlines()


def _amazon_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if "Amazon" in line]


def test_the_morning_report_states_a_night_that_stored_every_list(monkeypatch, tmp_path: Path) -> None:
    _week(tmp_path)

    assert _amazon_lines(_morning(monkeypatch, tmp_path, WEDNESDAY)) == [
        "Сбор списков Amazon: собран, списков сохранено: 2."
    ]


def test_the_morning_report_names_the_lists_a_partly_failed_night_did_not_store(monkeypatch, tmp_path: Path) -> None:
    _week(tmp_path, refused="science-math")

    assert _amazon_lines(_morning(monkeypatch, tmp_path, WEDNESDAY)) == [
        "Сбор списков Amazon: собран частично, списков сохранено: 1; не сохранены: Science & Math (amazon_refused). "
        "Amazon отказал; сегодня вручную не повторять."
    ]


def test_the_morning_report_states_a_failed_night_with_each_list_and_reason(monkeypatch, tmp_path: Path) -> None:
    _week(tmp_path, refused="history")

    assert _amazon_lines(_morning(monkeypatch, tmp_path, WEDNESDAY)) == [
        "Сбор списков Amazon: не удался, не сохранены: History (amazon_refused), Science & Math (amazon_refused). "
        "Amazon отказал; сегодня вручную не повторять."
    ]


def test_the_morning_report_states_a_pass_that_started_and_did_not_finish(monkeypatch, tmp_path: Path) -> None:
    history = AmazonListHistory(_history_file(tmp_path))
    site = _pages(HISTORY_LIST, SCIENCE_LIST)
    reports: list[list[str]] = []

    def fetch(url: str, allowance_seconds: float | None = None) -> Any:
        if not reports:
            reports.append(_morning(monkeypatch, tmp_path, WEDNESDAY))
        return site(url, allowance_seconds)

    fetch.calls = site.calls  # type: ignore[attr-defined]
    _night(history, WEDNESDAY, fetch)

    assert _amazon_lines(reports[0]) == ["Сбор списков Amazon: начат и не завершён (ещё идёт или был прерван)."]


@pytest.mark.parametrize("later_snapshot", [False, True], ids=["latest", "with-a-later-snapshot"])
def test_the_morning_report_counts_a_list_the_ended_pass_never_reached_as_not_stored(
    monkeypatch, tmp_path: Path, later_snapshot: bool
) -> None:
    history = AmazonListHistory(_history_file(tmp_path))
    site = _pages(HISTORY_LIST, SCIENCE_LIST)
    science_first_page = _settings(*LISTS).page_url(_settings(*LISTS).lists[1], 1)

    def fetch(url: str, allowance_seconds: float | None = None) -> Any:
        if url == science_first_page:
            raise RuntimeError("the pass stopped here")
        return site(url, allowance_seconds)

    fetch.calls = site.calls  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError):
        _night(history, WEDNESDAY, fetch)
    if later_snapshot:
        # A report for that Wednesday read after the next Wednesday stored the list still says it was not stored.
        _night(history, date(2026, 7, 15), _pages(HISTORY_LIST, SCIENCE_LIST))

    assert _amazon_lines(_morning(monkeypatch, tmp_path, WEDNESDAY)) == [
        "Сбор списков Amazon: собран частично, списков сохранено: 1; не сохранены: Science & Math "
        "(amazon_list_not_read). Дочитать вручную: ./scripts/collect-amazon-lists --list science-math."
    ]


def test_the_morning_report_says_a_due_pass_did_not_run(monkeypatch, tmp_path: Path) -> None:
    history = AmazonListHistory(_history_file(tmp_path))
    _night(history, WEDNESDAY, _pages(HISTORY_LIST, SCIENCE_LIST))

    assert _amazon_lines(_morning(monkeypatch, tmp_path, FRIDAY)) == [
        "Сбор списков Amazon: сегодня не проводился, хотя на эту ночь назначены списки. "
        "Дочитать вручную: ./scripts/collect-amazon-lists --list self-help."
    ]


def test_the_catch_up_command_names_each_list_of_the_night_not_saved(monkeypatch, tmp_path: Path) -> None:
    history = AmazonListHistory(_history_file(tmp_path))
    # A Friday list is missing too, and older: the bare command would read it first.
    site = _pages(HISTORY_LIST, SCIENCE_LIST, broken="history")
    site.serve("science-math", {"status": 301, "body": ""})
    _night(history, WEDNESDAY, site)

    assert _amazon_lines(_morning(monkeypatch, tmp_path, WEDNESDAY)) == [
        "Сбор списков Amazon: не удался, не сохранены: History (amazon_http), Science & Math (amazon_http). "
        "Дочитать вручную: ./scripts/collect-amazon-lists --list history --list science-math."
    ]


def test_the_catch_up_command_leaves_out_a_list_of_another_weekday_a_later_manual_pass_failed(
    monkeypatch, tmp_path: Path
) -> None:
    history = AmazonListHistory(_history_file(tmp_path))
    _night(history, WEDNESDAY, _pages(HISTORY_LIST, SCIENCE_LIST, broken="science-math"))
    # A manual pass later that Wednesday reads the oldest missing lists: last Friday's, then the night's.
    later = _pages(SELF_HELP_LIST, SCIENCE_LIST, broken="self-help")
    later.serve("science-math", {"status": 301, "body": ""})
    _night(history, WEDNESDAY, later, scheduled=False)

    assert _amazon_lines(_morning(monkeypatch, tmp_path, WEDNESDAY)) == [
        "Сбор списков Amazon: не удался, не сохранены: Self-Help (amazon_http), Science & Math (amazon_http). "
        "Дочитать вручную: ./scripts/collect-amazon-lists --list science-math."
    ]


def test_the_catch_up_command_quotes_a_list_identifier_that_is_not_a_plain_token() -> None:
    from autoscout.amazon_list_reporting import catch_up_command

    assert catch_up_command({"catch_up": ["history", "science math"]}) == (
        "./scripts/collect-amazon-lists --list history --list 'science math'"
    )


def test_a_refusal_earlier_the_same_night_forbids_the_catch_up_after_a_later_failed_pass(
    monkeypatch, tmp_path: Path
) -> None:
    history = AmazonListHistory(_history_file(tmp_path))
    _night(history, WEDNESDAY, _pages(HISTORY_LIST, SCIENCE_LIST, refused="history"))
    # A manual pass for the night's lists later that date fails on another error; the night's refusal still holds.
    wednesday_lists = (HISTORY_LIST, SCIENCE_LIST)
    later = _pages(*wednesday_lists, broken="history", lists=wednesday_lists)
    later.serve("science-math", {"status": 301, "body": ""})
    _night(history, WEDNESDAY, later, lists=wednesday_lists, scheduled=False)

    assert _amazon_lines(_morning(monkeypatch, tmp_path, WEDNESDAY)) == [
        "Сбор списков Amazon: не удался, не сохранены: History (amazon_http), Science & Math (amazon_http). "
        "Amazon отказал; сегодня вручную не повторять."
    ]


@pytest.mark.parametrize("day", [THURSDAY, SUNDAY, MONDAY], ids=["thursday", "sunday", "monday"])
def test_the_morning_report_says_nothing_of_amazon_on_a_night_with_no_list_due(
    monkeypatch, tmp_path: Path, day: date
) -> None:
    _week(tmp_path, refused="history")

    assert _amazon_lines(_morning(monkeypatch, tmp_path, day)) == []


def test_the_morning_report_says_briefly_that_this_machine_has_no_history(monkeypatch, tmp_path: Path) -> None:
    assert _amazon_lines(_morning(monkeypatch, tmp_path, WEDNESDAY)) == [
        "Сбор списков Amazon: файла истории списков на этой машине нет."
    ]
    assert not _history_file(tmp_path).exists()


# --- The doctor ---------------------------------------------------------------------------


def _doctor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, history_dir: Path) -> Any:
    """The read-only doctor of an idle machine, its weekly config beside the test's list configuration."""
    _config(tmp_path)
    monkeypatch.setenv(HISTORY_DIR_ENV, str(history_dir))
    seams = DoctorSeams(
        today=lambda: MONDAY,
        repo_inspect=lambda _allowlist: {"status": "ok", "branch": "main"},
        codex_probe=lambda: {"codex_available": True, "codex_version": "0.1.0"},
    )
    return diagnose(tmp_path / "weekly.json", tmp_path / "run", seams=seams)


def test_the_doctor_shows_the_last_pass_and_each_lists_last_snapshot_and_failure(monkeypatch, tmp_path: Path) -> None:
    history_file = _week(tmp_path / "machine", refused="self-help")
    before = history_file.read_bytes()

    report = _doctor(monkeypatch, tmp_path, history_file.parent)

    fact = report.facts["amazon_lists"]
    assert fact["status"] == "ok"
    assert fact["last_pass"] == {"date": "2026-07-10", "finished": True, "scheduled": True}
    assert [
        (item["list_id"], item["last_good_snapshot"], item["last_failure_date"], item["last_failure_reason_code"])
        for item in fact["lists"]
    ] == [
        ("history", "2026-07-08", None, None),
        ("science-math", "2026-07-08", None, None),
        ("self-help", None, "2026-07-10", "amazon_refused"),
    ]
    lines = render_russian(report).splitlines()
    start = lines.index("Списки Amazon: последний сбор 2026-07-10, завершён.")
    assert lines[start + 1 : start + 4] == [
        "— History: последний снимок 2026-07-08.",
        "— Science & Math: последний снимок 2026-07-08.",
        "— Self-Help: снимков нет; последний сбой 2026-07-10 (amazon_refused).",
    ]
    assert json.loads(render_json_report(report))["facts"]["amazon_lists"] == fact
    assert history_file.read_bytes() == before


def test_the_doctor_keeps_a_lists_last_failure_after_a_later_good_snapshot(monkeypatch, tmp_path: Path) -> None:
    history_file = _week(tmp_path / "machine", refused="self-help")
    _night(AmazonListHistory(history_file), date(2026, 7, 17), _pages(SELF_HELP_LIST))

    report = _doctor(monkeypatch, tmp_path, history_file.parent)

    (self_help,) = [item for item in report.facts["amazon_lists"]["lists"] if item["list_id"] == "self-help"]
    assert (self_help["last_good_snapshot"], self_help["last_failure_date"]) == ("2026-07-17", "2026-07-10")
    assert "— Self-Help: последний снимок 2026-07-17; последний сбой 2026-07-10 (amazon_refused)." in render_russian(
        report
    )


def test_the_doctor_names_a_missing_history_file_and_does_not_call_the_machine_broken(
    monkeypatch, tmp_path: Path
) -> None:
    history_dir = tmp_path / "machine" / "amazon"

    report = _doctor(monkeypatch, tmp_path, history_dir)

    assert report.facts["amazon_lists"] == {"history_file": HISTORY_FILENAME, "status": "missing"}
    assert report.diagnosis is DiagnosisClass.HEALTHY and exit_code_for(report) == EXIT_HEALTHY
    russian = render_russian(report)
    # Only that the file is missing: it may have been deleted or moved as well as never written.
    assert f"Списки Amazon: файла истории {HISTORY_FILENAME} на этой машине нет." in russian.splitlines()
    assert str(tmp_path) not in russian
    assert not history_dir.exists()

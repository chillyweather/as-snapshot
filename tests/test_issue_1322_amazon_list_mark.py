"""The weekly stage that writes the Amazon List Mark (#1322).

The history is built through the list pass with injected dates, capture clock
and page-fetch function, from the recorded pages of #1319, at most two lists
(four requests) a pass; nothing is requested from Amazon. The second
marketplace is written through the history's own ``append_snapshot``, as the
pass reads amazon.com only. The stage is exercised through the offline
fixture weekly run (its clock on 2026-07-13, a Monday), whose one current
candidate carries the ISBN of a listed book; earlier, undecided candidates
are seeded in Candidate History before the run. Assertions are made on
Candidate History, the run artifact, the run log and the rendered review.
"""

from __future__ import annotations

import csv
import json
import os
import re
import sqlite3
import time
from collections.abc import Callable
from contextlib import ExitStack
from contextlib import closing
from datetime import UTC
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from test_issue_640_description_adjudication_stage import _write_capture_fixture
from test_issue_640_description_adjudication_stage import _write_codex_fixture_config
from test_issue_640_description_adjudication_stage import _write_extraction_fixture

from autoscout.amazon_list_history import MISSING
from autoscout.amazon_list_history import UNUSABLE
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import HistoryError
from autoscout.amazon_list_history import Snapshot
from autoscout.amazon_list_history import StoredPosition
from autoscout.amazon_list_pass import run_pass
from autoscout.amazon_list_presentation import CSV_COLUMN as AMAZON_LISTS_CSV_COLUMN
from autoscout.amazon_list_presentation import DETAIL_LABEL as AMAZON_LISTS_LABEL
from autoscout.amazon_list_stage import AMAZON_LISTS_FIELD
from autoscout.amazon_list_stage import LIST_NOT_READ
from autoscout.amazon_list_stage import REASON_REPORT_BUSY
from autoscout.amazon_list_stage import REPORT_FILENAME
from autoscout.amazon_list_stage import STAGE_NAME
from autoscout.amazon_list_stage import ProductionAmazonListStage
from autoscout.amazon_list_stage import merged_mark
from autoscout.amazon_list_stage import run_amazon_list_marks
from autoscout.candidate_identity import candidate_id_for
from autoscout.isbn_completion import isbn13
from autoscout.russian_workflow import stage_message
from autoscout.weekly_report import WeeklyReportStore
from autoscout.weekly_workflow import STAGE_ORDER
from autoscout.weekly_workflow import WorkflowOutcome
from autoscout.weekly_workflow import bind_amazon_list_marks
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
from tests.test_issue_1321_amazon_book_history import CARDLESS
from tests.test_issue_1321_amazon_book_history import SNOWBALL
from tests.test_issue_1321_amazon_book_history import SNOWBALL_13
from tests.test_issue_1321_amazon_book_history import _without

RUN_DAY = "2026-07-13"
# List "a" is read on Wednesdays, list "b" on Fridays: due 2026-07-08 and 2026-07-10 for the run.
LIST_A = _list("a", 2, "wednesday")
LIST_B = _list("b", 3, "friday")
CARDLESS_13 = isbn13(CARDLESS)
# Rank 2 of the recorded page 1, a print book with a card.
RANK_TWO_13 = "9780063443914"
# A valid ISBN on no stored list.
UNLISTED_13 = "9780306406157"

KEPT_KEY = "kept book|kept author"
NO_ISBN_KEY = "no isbn book|no isbn author"
UNLISTED_KEY = "unlisted book|unlisted author"
DECIDED_KEY = "decided book|decided author"


# --- The history --------------------------------------------------------------------------


def _night(history: AmazonListHistory, day: date, listing: dict[str, Any], first: str, second: str = PAGE_2) -> int:
    """One pass on *day* reading *listing* only; returns the requests it made (at most four)."""
    settings = _settings(listing)
    site = Site(settings).serve(listing["list_id"], first, second)
    captured = datetime(day.year, day.month, day.day, 22, 40, 5, tzinfo=UTC)
    run_pass(settings, history, today=day, now=lambda: captured, fetch=site, pause=lambda _: None)
    assert len(site.calls) <= 4
    return len(site.calls)


def _german(day: date, *positions: StoredPosition) -> Snapshot:
    return Snapshot("amazon.de", "biografien", day, 187254, "Biografien", f"{day.isoformat()}T21:00:00Z", positions)


def _build_history(path: Path, *, german: bool = True) -> AmazonListHistory:
    """Four nights of amazon.com through the pass, and one night of amazon.de through ``append_snapshot``.

    - 2026-07-01: list "a", the recorded pages: the Snowball at rank 3, the card-less book at rank 35;
    - 2026-07-03: list "b", the recorded pages without the card-less book;
    - 2026-07-08: list "a" again, without the card-less book: it is on no newest amazon.com snapshot;
    - 2026-07-10: list "b" refused: its snapshot since its due date is missing;
    - 2026-07-09: amazon.de, the Snowball at rank 4 and the card-less book at rank 7, both with a card.
    """
    history = AmazonListHistory(path)
    _night(history, date(2026, 7, 1), LIST_A, PAGE_1)
    _night(history, date(2026, 7, 3), LIST_B, _without(PAGE_1, CARDLESS))
    _night(history, date(2026, 7, 8), LIST_A, _without(PAGE_1, CARDLESS))
    assert _night(history, date(2026, 7, 10), LIST_B, BOT_CHECK, BOT_CHECK) == 1
    if german:
        history.append_snapshot(
            _german(
                date(2026, 7, 9),
                StoredPosition(4, SNOWBALL, "print", SNOWBALL_13, True, "The Snowball", None, "4.4", 120),
                StoredPosition(7, CARDLESS, "print", CARDLESS_13, True, "Kept", None, "4.1", 33),
            )
        )
    return history


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "amazon-best-sellers.json"
    path.write_text(json.dumps(_raw_settings(LIST_A, LIST_B)), encoding="utf-8")
    return path


# --- The fixture run ----------------------------------------------------------------------


def _record(key: str, isbn: str = "", **extra: Any) -> dict[str, Any]:
    title, author = (part.title() for part in key.split("|"))
    return {
        "candidate_id": candidate_id_for(key),
        "identity_key": key,
        "title": title,
        "primary_authors": [author],
        "editor_status": "",
        "editor_note": "",
        "first_seen_date": "2026-06-29",
        "last_seen_date": "2026-06-29",
        **({"isbn": isbn} if isbn else {}),
        **extra,
    }


def _old_entry(marketplace: str, rank: int, day: str) -> dict[str, Any]:
    """An entry written by an earlier run: its dates are older than any snapshot of this history."""
    return {
        "marketplace": marketplace,
        "identifier": CARDLESS,
        "rating": None,
        "ratings_count": None,
        "rating_date": None,
        "last_seen": day,
        "positions": [
            {
                "list_id": "a" if marketplace == "amazon.com" else "biografien",
                "category_number": 2 if marketplace == "amazon.com" else 187254,
                "display_name": "Biographies & Memoirs" if marketplace == "amazon.com" else "Biografien",
                "identifier": CARDLESS,
                "snapshot_date": day,
                "rank": rank,
                "previous_snapshot_date": None,
                "previous_rank": None,
                "first_seen": day,
                "weeks_on_list": 1,
            }
        ],
    }


def _seeded_history() -> list[dict[str, Any]]:
    return [
        _record(KEPT_KEY, CARDLESS, **{AMAZON_LISTS_FIELD: [_old_entry("amazon.com", 40, "2026-06-24")]}),
        _record(NO_ISBN_KEY),
        _record(UNLISTED_KEY, UNLISTED_13),
        _record(DECIDED_KEY, RANK_TWO_13, editor_status="interested"),
    ]


def _out(state_dir: Path) -> Path:
    """The run directory beside a fixture run's state directory."""
    return state_dir.parent / "run"


class _RunDay:
    def today(self) -> date:
        return date.fromisoformat(RUN_DAY)


def _run(
    tmp_path: Path,
    *,
    stage: Any = None,
    isbn: str = SNOWBALL_13,
    seed: list[dict[str, Any]] | None = None,
    presentation: Callable[[Any, Path], Any] | None = None,
) -> tuple[Path, Any]:
    """The offline fixture weekly run, its one current candidate carrying *isbn*, with *stage* bound.

    Its state directory is ``state`` beside the run directory, on the backend the suite selects, seeded
    with *seed* as Candidate History; it is returned with the result.
    """
    tmp_path.mkdir(parents=True, exist_ok=True)
    config_path = _write_codex_fixture_config(tmp_path)
    output_dir = tmp_path / "run"
    output_dir.mkdir(exist_ok=True)
    state_dir = tmp_path / "state"
    seed_state(state_dir, candidate_history=seed or [])
    _write_capture_fixture(tmp_path, output_dir)
    adapters = deterministic_adapters()
    adapters.amazon_lists = stage
    adapters.clock = _RunDay()
    if presentation is not None:
        adapters.presentation = presentation(adapters.presentation, output_dir)
    adapters.capture.prepare(config_path, output_dir, live=False)
    _write_extraction_fixture(output_dir)
    worklist = json.loads((output_dir / "codex-extraction-worklist.json").read_text(encoding="utf-8"))
    extraction = output_dir / str(worklist["work_items"][0]["expected_extraction_file"])
    payload = json.loads(extraction.read_text(encoding="utf-8"))
    if isbn:
        payload["entries"][0]["isbn"] = isbn
    extraction.write_text(json.dumps(payload), encoding="utf-8")
    result = run_weekly_workflow(config_path, output_dir, state_dir, adapters=adapters)
    return state_dir, result


def _stage(tmp_path: Path, *, german: bool = True) -> ProductionAmazonListStage:
    history_file = tmp_path / "amazon" / "history.sqlite3"
    _build_history(history_file, german=german)
    config = _config(tmp_path)
    return ProductionAmazonListStage(history_file=lambda: history_file, config_file=lambda: config)


def _marked_run(tmp_path: Path, *, german: bool = True, seed: list[dict[str, Any]] | None = None) -> Path:
    state_dir, result = _run(tmp_path, stage=_stage(tmp_path, german=german), seed=seed)
    assert result.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION
    return state_dir


def _history_record(state_dir: Path, key: str) -> dict[str, Any]:
    (record,) = [record for record in read_state(state_dir, "candidate_history") if record["identity_key"] == key]
    return record


def _current_record(state_dir: Path) -> dict[str, Any]:
    return _history_record(state_dir, "test book|test author")


def _log_entry(result: Any) -> dict[str, Any]:
    (entry,) = [entry for entry in result.log if entry.get("stage") == STAGE_NAME]
    return entry


def _snowball_com() -> dict[str, Any]:
    return {
        "marketplace": "amazon.com",
        "identifier": SNOWBALL,
        "rating": "4.6",
        "ratings_count": 5075,
        "rating_date": "2026-07-08",
        "last_seen": "2026-07-08",
        "positions": [
            {
                "list_id": "a",
                "category_number": 2,
                "display_name": "Biographies & Memoirs",
                "identifier": SNOWBALL,
                "snapshot_date": "2026-07-08",
                "rank": 3,
                "previous_snapshot_date": "2026-07-01",
                "previous_rank": 3,
                "first_seen": "2026-07-01",
                "weeks_on_list": 2,
            },
            {
                "list_id": "b",
                "category_number": 3,
                "display_name": "Biographies & Memoirs",
                "identifier": SNOWBALL,
                "snapshot_date": "2026-07-03",
                "rank": 3,
                "previous_snapshot_date": None,
                "previous_rank": None,
                "first_seen": "2026-07-03",
                "weeks_on_list": 1,
            },
        ],
    }


def _snowball_de() -> dict[str, Any]:
    return {
        "marketplace": "amazon.de",
        "identifier": SNOWBALL,
        "rating": "4.4",
        "ratings_count": 120,
        "rating_date": "2026-07-09",
        "last_seen": "2026-07-09",
        "positions": [
            {
                "list_id": "biografien",
                "category_number": 187254,
                "display_name": "Biografien",
                "identifier": SNOWBALL,
                "snapshot_date": "2026-07-09",
                "rank": 4,
                "previous_snapshot_date": None,
                "previous_rank": None,
                "first_seen": "2026-07-09",
                "weeks_on_list": 1,
            }
        ],
    }


# --- The stage in the run -----------------------------------------------------------------


def test_the_stage_runs_after_every_completion_stage_and_before_the_review() -> None:
    assert STAGE_ORDER.index("isbn-completion") < STAGE_ORDER.index(STAGE_NAME)
    assert STAGE_ORDER.index("russian-edition-completion") < STAGE_ORDER.index(STAGE_NAME)
    assert STAGE_ORDER[STAGE_ORDER.index(STAGE_NAME) + 1] == "review"
    assert stage_message(STAGE_NAME) == "Отмечаю книги из списков бестселлеров Amazon..."


def test_a_found_candidate_gets_one_mark_in_candidate_history(tmp_path: Path) -> None:
    state_dir, result = _run(tmp_path, stage=_stage(tmp_path, german=False))

    assert _current_record(state_dir)[AMAZON_LISTS_FIELD] == [_snowball_com()]
    stages = [entry["stage"] for entry in result.log]
    assert stages.index(STAGE_NAME) < stages.index("review")
    entry = _log_entry(result)
    assert entry["status"] == "ok" and entry["detail"]["marks_set"] == 1
    # The current snapshot rows carry the mark history holds.
    (row,) = json.loads((_out(state_dir) / "scouting-candidates.json").read_text(encoding="utf-8"))
    assert row[AMAZON_LISTS_FIELD] == [_snowball_com()]


def test_a_candidate_on_lists_of_two_marketplaces_gets_one_mark_with_two_entries(tmp_path: Path) -> None:
    state_dir = _marked_run(tmp_path)

    assert _current_record(state_dir)[AMAZON_LISTS_FIELD] == [_snowball_com(), _snowball_de()]


def test_a_candidate_collected_after_its_lists_night_gets_that_snapshots_position_in_the_same_run(
    tmp_path: Path,
) -> None:
    state_dir = _marked_run(tmp_path, german=False)

    record = _current_record(state_dir)
    assert record["first_seen_date"] == RUN_DAY
    ((entry,),) = [record[AMAZON_LISTS_FIELD]]
    assert {position["list_id"]: position["snapshot_date"] for position in entry["positions"]} == {
        "a": "2026-07-08",
        "b": "2026-07-03",
    }


def test_an_entry_of_a_marketplace_without_the_book_is_kept_while_another_marketplaces_is_replaced(
    tmp_path: Path,
) -> None:
    seeded = _seeded_history()
    seeded[0][AMAZON_LISTS_FIELD] = [
        _old_entry("amazon.com", 40, "2026-06-24"),
        _old_entry("amazon.de", 9, "2026-06-25"),
    ]

    state_dir = _marked_run(tmp_path, seed=seeded)

    com, de = _history_record(state_dir, KEPT_KEY)[AMAZON_LISTS_FIELD]
    # On no newest amazon.com snapshot: the stored entry stays, its dates included.
    assert com == _old_entry("amazon.com", 40, "2026-06-24")
    assert de["marketplace"] == "amazon.de" and de["last_seen"] == "2026-07-09"
    assert [(position["rank"], position["snapshot_date"]) for position in de["positions"]] == [(7, "2026-07-09")]
    assert (de["rating"], de["ratings_count"], de["rating_date"]) == ("4.1", 33, "2026-07-09")


def test_a_missing_list_changes_no_mark_for_that_list(tmp_path: Path) -> None:
    state_dir = _marked_run(tmp_path, german=False)
    first = _current_record(state_dir)[AMAZON_LISTS_FIELD]
    # The same history and one more refused night of list "b", then a second run over this run's history.
    seeded = read_state(state_dir, "candidate_history")
    history = AmazonListHistory(tmp_path / "amazon" / "history.sqlite3")
    _night(history, date(2026, 7, 11), LIST_B, BOT_CHECK, BOT_CHECK)

    again = tmp_path / "again"
    config = _config(tmp_path)
    stage = ProductionAmazonListStage(history_file=lambda: history.path, config_file=lambda: config)
    output_again, result = _run(again, stage=stage, seed=seeded)

    (position_b,) = [position for position in first[0]["positions"] if position["list_id"] == "b"]
    assert position_b["snapshot_date"] == "2026-07-03"
    assert _current_record(output_again)[AMAZON_LISTS_FIELD] == first
    assert _log_entry(result)["detail"]["marks_changed"] == 0


def test_a_candidate_without_an_isbn_or_on_no_list_gets_no_mark_and_a_decided_one_is_not_checked(
    tmp_path: Path,
) -> None:
    state_dir, result = _run(tmp_path, stage=_stage(tmp_path), isbn="", seed=_seeded_history())

    for key in ("test book|test author", NO_ISBN_KEY, UNLISTED_KEY, DECIDED_KEY):
        assert AMAZON_LISTS_FIELD not in _history_record(state_dir, key)
    detail = _log_entry(result)["detail"]
    # Checked: the current candidate and three undecided seeded ones; with an ISBN: the kept and the unlisted.
    assert (detail["candidates_checked"], detail["candidates_with_isbn"], detail["candidates_found"]) == (4, 2, 1)


def test_the_run_artifact_names_the_lists_and_holds_counts_only(tmp_path: Path) -> None:
    state_dir = _marked_run(tmp_path, seed=_seeded_history())

    artifact = json.loads((_out(state_dir) / REPORT_FILENAME).read_text(encoding="utf-8"))

    assert artifact == {
        "date": RUN_DAY,
        "status": "ok",
        "lists": {
            "current": [{"marketplace": "amazon.com", "list_id": "a", "snapshot_date": "2026-07-08"}],
            "missing": [
                {
                    "marketplace": "amazon.com",
                    "list_id": "b",
                    "due_date": "2026-07-10",
                    "reason_code": "amazon_refused",
                    "last_good_snapshot": "2026-07-03",
                }
            ],
        },
        # No list is read on the run's weekday (#1324).
        "due_today": [],
        "candidates_checked": 4,
        "candidates_with_isbn": 3,
        "candidates_found": 2,
        "marks_set": 1,
        "marks_changed": 1,
        "marketplaces": {
            "amazon.com": {"candidates_found": 1, "stored_positions": {"print": 108, "other": 92}},
            "amazon.de": {"candidates_found": 2, "stored_positions": {"print": 2, "other": 0}},
        },
        "projected": {"current": 1, "latest": 1},
    }
    assert "Snowball" not in json.dumps(artifact)


def test_a_list_no_pass_tried_since_its_due_date_is_missing_as_not_read(tmp_path: Path) -> None:
    history_file = tmp_path / "amazon" / "history.sqlite3"
    history = AmazonListHistory(history_file)
    _night(history, date(2026, 7, 1), LIST_A, PAGE_1)
    config = _config(tmp_path)
    stage = ProductionAmazonListStage(history_file=lambda: history_file, config_file=lambda: config)

    state_dir, _result = _run(tmp_path, stage=stage)

    artifact = json.loads((_out(state_dir) / REPORT_FILENAME).read_text(encoding="utf-8"))
    assert [(item["list_id"], item["reason_code"]) for item in artifact["lists"]["missing"]] == [
        ("a", LIST_NOT_READ),
        ("b", LIST_NOT_READ),
    ]
    # The list missing since 2026-07-08 still answers from its older newest snapshot.
    (entry,) = _current_record(state_dir)[AMAZON_LISTS_FIELD]
    assert [(position["list_id"], position["snapshot_date"]) for position in entry["positions"]] == [
        ("a", "2026-07-01")
    ]


# --- No outcome stops the run -------------------------------------------------------------


def test_a_missing_history_file_is_reported_creates_nothing_and_the_run_goes_on(tmp_path: Path) -> None:
    history_file = tmp_path / "amazon" / "history.sqlite3"
    config = _config(tmp_path)
    stage = ProductionAmazonListStage(history_file=lambda: history_file, config_file=lambda: config)

    state_dir, result = _run(tmp_path, stage=stage)

    entry = _log_entry(result)
    assert entry["status"] == "skipped" and entry["detail"] == {
        "status": "skipped",
        "reason_code": MISSING,
        "due_today": [],
        "projected": {"current": 0, "latest": 0},
    }
    assert not history_file.parent.exists()
    assert AMAZON_LISTS_FIELD not in _current_record(state_dir)
    assert result.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION
    assert (_out(state_dir) / "weekly-review.html").exists()


class _RaisingStage:
    def complete(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("boom")


def test_a_failing_stage_never_stops_the_run(tmp_path: Path) -> None:
    state_dir, result = _run(tmp_path, stage=_RaisingStage())

    entry = _log_entry(result)
    assert entry["status"] == "failed" and entry["detail"] == {"status": "failed", "exception_type": "RuntimeError"}
    assert (_out(state_dir) / "weekly-review.html").exists()


def test_the_stage_is_off_unless_bound_and_the_binding_keeps_an_injected_stage() -> None:
    assert deterministic_adapters().amazon_lists is None
    injected = _RaisingStage()
    adapters = deterministic_adapters()
    adapters.amazon_lists = injected
    bind_amazon_list_marks(adapters)
    fresh = deterministic_adapters()
    bind_amazon_list_marks(fresh)
    assert adapters.amazon_lists is injected
    assert isinstance(fresh.amazon_lists, ProductionAmazonListStage)


# --- The mark does not rank ---------------------------------------------------------------


def _review_order(state_dir: Path) -> dict[str, Any]:
    """What order, tabs and visibility the review shows: the editor rows in order, and the review files.

    The mark's own lines (#1323) are left out: the HTML detail line, the Markdown column and the CSV column.
    """
    with (_out(state_dir) / "editor-facing.csv").open(encoding="utf-8", newline="") as handle:
        rows = [
            {key: value for key, value in row.items() if key != AMAZON_LISTS_CSV_COLUMN}
            for row in csv.DictReader(handle)
        ]
    html = (_out(state_dir) / "weekly-review.html").read_text(encoding="utf-8")
    html = re.sub(rf"<dt>{AMAZON_LISTS_LABEL}</dt><dd>.*?</dd>", "", html)
    markdown = (_out(state_dir) / "weekly-review.md").read_text(encoding="utf-8")
    return {"csv": rows, "html": html, "markdown": _without_markdown_column(markdown, AMAZON_LISTS_LABEL)}


def _without_markdown_column(markdown: str, name: str) -> str:
    """*markdown* with the column *name* taken out of the table that has it."""
    lines = markdown.split("\n")
    start = next((i for i, line in enumerate(lines) if line.startswith("| ") and name in line.split(" | ")), None)
    if start is None:
        return markdown
    index = lines[start].split(" | ").index(name)
    end = start
    while end < len(lines) and lines[end].startswith("|"):
        end += 1
    header = lines[start].split(" | ")
    del header[index]
    delimiter = lines[start + 1].split("|")
    del delimiter[index + 1]
    rows = []
    for line in lines[start + 2 : end]:
        cells = line.split(" | ")
        del cells[index]
        rows.append(" | ".join(cells))
    return "\n".join([*lines[:start], " | ".join(header), "|".join(delimiter), *rows, *lines[end:]])


def test_the_review_is_the_same_with_and_without_marks(tmp_path: Path) -> None:
    marked = _marked_run(tmp_path / "marked", seed=_seeded_history())
    plain, _result = _run(tmp_path / "plain", seed=_seeded_history())

    assert _current_record(marked)[AMAZON_LISTS_FIELD]
    # The review shows the mark (#1323), and only its own lines differ.
    for name in ("weekly-review.html", "weekly-review.md", "editor-facing.csv"):
        assert "Amazon.com: " in (_out(marked) / name).read_text(encoding="utf-8")
    html = _review_order(marked)["html"]
    # Several cards, marked and unmarked, decided and not, so their order and tabs are compared too.
    assert all(title in html for title in ("Test Book", "Kept Book", "Unlisted Book", "No Isbn Book", "Decided Book"))
    assert _review_order(marked) == _review_order(plain)


def test_the_same_history_and_inputs_give_byte_identical_marks_and_artifact(tmp_path: Path) -> None:
    first = _marked_run(tmp_path / "one", seed=_seeded_history())
    second = _marked_run(tmp_path / "two", seed=_seeded_history())

    for name in (REPORT_FILENAME, "scouting-candidates.json"):
        assert (_out(first) / name).read_bytes() == (_out(second) / name).read_bytes()
    marks = [
        [record.get(AMAZON_LISTS_FIELD) for record in read_state(state_dir, "candidate_history")]
        for state_dir in (first, second)
    ]
    assert marks[0] == marks[1]


@pytest.mark.parametrize("version", [1, 3])
def test_a_history_of_another_schema_is_reported_and_left_as_it_is(tmp_path: Path, version: int) -> None:
    history_file = tmp_path / "amazon" / "history.sqlite3"
    history_file.parent.mkdir(parents=True)
    with closing(sqlite3.connect(history_file)) as connection:
        connection.execute(f"PRAGMA user_version = {version}")
    before = history_file.read_bytes()
    config = _config(tmp_path)
    stage = ProductionAmazonListStage(history_file=lambda: history_file, config_file=lambda: config)

    _state_dir, result = _run(tmp_path, stage=stage)

    assert _log_entry(result)["detail"] == {
        "status": "skipped",
        "reason_code": "amazon_history_schema",
        "due_today": [],
        "projected": {"current": 0, "latest": 0},
    }
    assert history_file.read_bytes() == before


# --- The mark never moves backwards (review of #1322) ---------------------------------------


def _position(list_id: str, day: str, rank: int, identifier: str = SNOWBALL) -> dict[str, Any]:
    return {
        "list_id": list_id,
        "category_number": 2 if list_id == "a" else 3,
        "display_name": "Biographies & Memoirs",
        "identifier": identifier,
        "snapshot_date": day,
        "rank": rank,
        "previous_snapshot_date": None,
        "previous_rank": None,
        "first_seen": day,
        "weeks_on_list": 1,
    }


def _entry(
    *positions: dict[str, Any], rating: tuple[str | None, int | None, str | None], last_seen: str
) -> dict[str, Any]:
    best = min(positions, key=lambda position: (position["rank"], position["list_id"]))
    return {
        "marketplace": "amazon.com",
        "identifier": best["identifier"],
        "rating": rating[0],
        "ratings_count": rating[1],
        "rating_date": rating[2],
        "last_seen": last_seen,
        "positions": list(positions),
    }


STORED = _entry(
    _position("a", "2026-07-08", 3),
    _position("b", "2026-07-03", 5),
    rating=("4.6", 5075, "2026-07-08"),
    last_seen="2026-07-08",
)


def test_a_history_rebuilt_with_one_list_keeps_the_other_lists_position() -> None:
    update = _entry(_position("a", "2026-07-15", 2), rating=("4.7", 5200, "2026-07-15"), last_seen="2026-07-15")

    # The rebuilt history holds list "a" only.
    (merged,) = merged_mark([STORED], [update], {"amazon.com": {"a": "2026-07-15"}})

    assert merged["positions"] == [_position("a", "2026-07-15", 2), _position("b", "2026-07-03", 5)]
    assert (merged["rating"], merged["rating_date"], merged["last_seen"]) == ("4.7", "2026-07-15", "2026-07-15")


def test_a_history_restored_from_an_older_copy_changes_nothing() -> None:
    update = _entry(_position("a", "2026-07-01", 9), rating=("4.1", 4000, "2026-07-01"), last_seen="2026-07-01")

    merged = merged_mark([STORED], [update], {"amazon.com": {"a": "2026-07-01", "b": "2026-07-03"}})

    assert merged == [STORED]


def test_a_book_that_dropped_off_one_list_loses_that_position_while_the_other_is_updated() -> None:
    update = _entry(
        _position("b", "2026-07-10", 7, identifier=CARDLESS), rating=(None, None, None), last_seen="2026-07-10"
    )

    # List "a" has a snapshot of 2026-07-15 without the book.
    (merged,) = merged_mark([STORED], [update], {"amazon.com": {"a": "2026-07-15", "b": "2026-07-10"}})

    assert merged["positions"] == [_position("b", "2026-07-10", 7, identifier=CARDLESS)]
    assert merged["identifier"] == CARDLESS
    # An answer without a rating keeps the stored one.
    assert (merged["rating"], merged["ratings_count"], merged["rating_date"]) == ("4.6", 5075, "2026-07-08")
    assert merged["last_seen"] == "2026-07-10"


def test_an_older_rating_never_replaces_a_newer_one() -> None:
    # The newest card of the book is older than the stored rating; its positions are newer.
    update = _entry(
        _position("a", "2026-07-15", 1),
        _position("b", "2026-07-10", 4),
        rating=("4.2", 100, "2026-07-05"),
        last_seen="2026-07-15",
    )

    (merged,) = merged_mark([STORED], [update], {"amazon.com": {"a": "2026-07-15", "b": "2026-07-10"}})

    assert (merged["rating"], merged["ratings_count"], merged["rating_date"]) == ("4.6", 5075, "2026-07-08")
    assert merged["positions"] == update["positions"]


def test_a_newer_card_without_a_rating_keeps_the_stored_rating_and_a_later_rating_replaces_it() -> None:
    week_1 = _entry(_position("a", "2026-07-08", 3), rating=("4.6", 1000, "2026-07-08"), last_seen="2026-07-08")
    # Week 2's card shows no rating; the history still dates the answer by that card.
    week_2 = _entry(_position("a", "2026-07-15", 2), rating=(None, None, "2026-07-15"), last_seen="2026-07-15")
    week_3 = _entry(_position("a", "2026-07-22", 1), rating=("4.7", 1100, "2026-07-22"), last_seen="2026-07-22")

    (kept,) = merged_mark([week_1], [week_2], {"amazon.com": {"a": "2026-07-15"}})
    (replaced,) = merged_mark([kept], [week_3], {"amazon.com": {"a": "2026-07-22"}})

    assert (kept["rating"], kept["ratings_count"], kept["rating_date"]) == ("4.6", 1000, "2026-07-08")
    assert (kept["positions"], kept["last_seen"]) == (week_2["positions"], "2026-07-15")
    assert (replaced["rating"], replaced["ratings_count"], replaced["rating_date"]) == ("4.7", 1100, "2026-07-22")


def test_a_run_over_a_history_restored_from_an_older_copy_keeps_every_mark(tmp_path: Path) -> None:
    state_dir = _marked_run(tmp_path / "first")
    seeded = read_state(state_dir, "candidate_history")
    marks = {record["identity_key"]: record.get(AMAZON_LISTS_FIELD) for record in seeded}
    # The copy holds the first night of list "a" only: older positions, an older rating.
    older = tmp_path / "older" / "history.sqlite3"
    _night(AmazonListHistory(older), date(2026, 7, 1), LIST_A, PAGE_1)
    config = _config(tmp_path)
    stage = ProductionAmazonListStage(history_file=lambda: older, config_file=lambda: config)

    again, result = _run(tmp_path / "again", stage=stage, seed=seeded)

    assert {
        record["identity_key"]: record.get(AMAZON_LISTS_FIELD) for record in read_state(again, "candidate_history")
    } == marks
    assert _log_entry(result)["detail"]["marks_changed"] == 0


# --- A history that cannot be read still shows the stored marks --------------------------


def test_the_stored_marks_stay_on_the_snapshot_rows_when_the_history_file_is_gone(tmp_path: Path) -> None:
    state_dir = _marked_run(tmp_path / "first", german=False)
    seeded = read_state(state_dir, "candidate_history")
    history_file = tmp_path / "first" / "amazon" / "history.sqlite3"
    history_file.unlink()
    config = _config(tmp_path)
    stage = ProductionAmazonListStage(history_file=lambda: history_file, config_file=lambda: config)

    again, result = _run(tmp_path / "again", stage=stage, seed=seeded)

    detail = _log_entry(result)["detail"]
    assert (detail["status"], detail["reason_code"]) == ("skipped", MISSING)
    (row,) = json.loads((_out(again) / "scouting-candidates.json").read_text(encoding="utf-8"))
    assert row[AMAZON_LISTS_FIELD] == [_snowball_com()]
    assert [record.get(AMAZON_LISTS_FIELD) for record in read_state(again, "candidate_history")] == [
        record.get(AMAZON_LISTS_FIELD) for record in seeded
    ]


# --- A busy report directory skips the stage ----------------------------------------------


class _ReportHeldAtStageStart:
    """The run's presentation; while the stage is announced, another writer (a render) holds the report lock."""

    def __init__(self, inner: Any, output_dir: Path, held: ExitStack) -> None:
        self._inner = inner
        self._output_dir = output_dir
        self._held = held

    def announce(self, stage: str) -> None:
        if stage == STAGE_NAME:
            self._held.enter_context(WeeklyReportStore(self._output_dir).transaction("render-review"))
        self._inner.announce(stage)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _ReleasingStage:
    """The stage; the other writer lets the report lock go once the stage returned."""

    def __init__(self, inner: Any, held: ExitStack) -> None:
        self._inner = inner
        self._held = held

    def complete(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return self._inner.complete(*args, **kwargs)
        finally:
            self._held.close()


def test_a_report_lock_another_writer_holds_skips_the_stage_and_the_run_goes_on(tmp_path: Path) -> None:
    with ExitStack() as held:
        state_dir, result = _run(
            tmp_path,
            stage=_ReleasingStage(_stage(tmp_path), held),
            seed=_seeded_history(),
            presentation=lambda inner, output_dir: _ReportHeldAtStageStart(inner, output_dir, held),
        )

    entry = _log_entry(result)
    assert entry["status"] == "skipped"
    assert entry["detail"] == {"status": "skipped", "reason_code": REASON_REPORT_BUSY}
    assert result.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION
    # Nothing was written: the seeded mark is as it was, and the current candidate has none.
    assert AMAZON_LISTS_FIELD not in _current_record(state_dir)
    assert _history_record(state_dir, KEPT_KEY)[AMAZON_LISTS_FIELD] == [_old_entry("amazon.com", 40, "2026-06-24")]
    assert (_out(state_dir) / "weekly-review.html").exists()


# --- The history read directly ------------------------------------------------------------


def _stage_alone(tmp_path: Path, history_file: Path) -> tuple[dict[str, Any], Path]:
    """The stage alone, outside a run, over *history_file* and the seeded Candidate History."""
    state_dir = tmp_path / "state"
    seed_state(state_dir, candidate_history=[*_seeded_history(), _record("test book|test author", SNOWBALL_13)])
    output_dir = tmp_path / "run"
    output_dir.mkdir()
    result = run_amazon_list_marks(
        output_dir, state_dir, effective_date=RUN_DAY, history_file=history_file, config_file=_config(tmp_path)
    )
    return result, state_dir


def test_the_lists_the_marks_and_the_counts_describe_one_state_of_the_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from autoscout import amazon_list_history

    history_file = tmp_path / "amazon" / "history.sqlite3"
    _build_history(history_file)
    connect = sqlite3.connect
    landed: list[bool] = []

    def a_pass_stores_list_a(statement: str) -> None:
        # Another pass stores list "a" for 2026-07-12, the Snowball alone at rank 1, as the last read starts.
        if "GROUP BY marketplace, kind" not in statement or landed:
            return
        writer = connect(history_file, isolation_level=None, timeout=0)
        try:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(
                "INSERT INTO snapshots VALUES ('amazon.com', 'a', '2026-07-12', 2, 'Biographies & Memoirs',"
                " '2026-07-12T22:40:05Z')"
            )
            writer.execute(
                "INSERT INTO positions VALUES ('amazon.com', 'a', '2026-07-12', 1, ?, 'print', ?, 1,"
                " 'The Snowball', NULL, '4.6', 5100)",
                (SNOWBALL, SNOWBALL_13),
            )
            writer.execute("COMMIT")
            landed.append(True)
        except sqlite3.OperationalError:
            # The history is held by the stage's read transaction: the pass would store it once that ends.
            writer.execute("ROLLBACK")
            landed.append(False)
        finally:
            writer.close()

    def traced(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(a_pass_stores_list_a)
        return connection

    monkeypatch.setattr(amazon_list_history.sqlite3, "connect", traced)
    result, state_dir = _stage_alone(tmp_path, history_file)

    # Refused while the read transaction holds the file, or landed in a state the stage no longer reads.
    assert landed
    assert result["lists"]["current"] == [{"marketplace": "amazon.com", "list_id": "a", "snapshot_date": "2026-07-08"}]
    assert result["marketplaces"]["amazon.com"]["stored_positions"] == {"print": 108, "other": 92}
    assert _history_record(state_dir, "test book|test author")[AMAZON_LISTS_FIELD] == [_snowball_com(), _snowball_de()]


def test_a_history_another_process_holds_locked_is_unusable_at_once_and_skips_the_stage(tmp_path: Path) -> None:
    history_file = tmp_path / "amazon" / "history.sqlite3"
    _build_history(history_file)
    with closing(sqlite3.connect(history_file, isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        started = time.monotonic()
        with pytest.raises(HistoryError) as refused:
            AmazonListHistory.read_only(history_file)
        waited = time.monotonic() - started
        result, state_dir = _stage_alone(tmp_path, history_file)
        holder.execute("ROLLBACK")

    assert refused.value.reason_code == UNUSABLE and waited < 1.0
    assert (result["status"], result["reason_code"]) == ("skipped", UNUSABLE)
    assert _history_record(state_dir, KEPT_KEY)[AMAZON_LISTS_FIELD] == [_old_entry("amazon.com", 40, "2026-06-24")]
    assert AMAZON_LISTS_FIELD not in _history_record(state_dir, "test book|test author")


def test_a_directory_at_the_history_path_is_unusable_not_missing(tmp_path: Path) -> None:
    history_file = tmp_path / "amazon" / "history.sqlite3"
    history_file.mkdir(parents=True)

    with pytest.raises(HistoryError) as refused:
        AmazonListHistory.read_only(history_file)

    assert refused.value.reason_code == UNUSABLE


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="directory permissions bind a non-root POSIX user")
def test_a_history_directory_that_refuses_access_is_unusable_not_missing(tmp_path: Path) -> None:
    history_file = tmp_path / "amazon" / "history.sqlite3"
    _build_history(history_file)
    history_file.parent.chmod(0)
    try:
        with pytest.raises(HistoryError) as refused:
            AmazonListHistory.read_only(history_file)
    finally:
        history_file.parent.chmod(0o700)

    assert refused.value.reason_code == UNUSABLE

"""Issue #1246: each book has a permanent number the editor can dictate.

Product rule changed by #1246 (decided by the operator on 2026-11-27): the
``#`` of the review is the book's permanent number, given once when the book
enters Candidate History, never its place in the rendered list.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest
from state_store_support import read_state
from state_store_support import seed_state
from state_store_support import state_snapshot

from autoscout import fit_scores
from autoscout import pw_history_backfill
from autoscout import review_cards
from autoscout.__main__ import main
from autoscout.git_envelope import GUARD_FILENAME
from autoscout.pw_history_backfill import backfill_pw_history
from autoscout.review_rendering import render_review
from tests.test_pw_history_backfill import DESCRIPTION as PW_DESCRIPTION
from tests.test_pw_history_backfill import ROW as PW_ROW

RUN_DATE = "2026-11-20"


def _key(index: int) -> str:
    return f"book {index}|author {index}"


def _id(index: int) -> str:
    return f"candidate-{index:024x}"


def _record(index: int, added: str, **fields: Any) -> dict[str, Any]:
    return {
        "identity_key": _key(index),
        "candidate_id": _id(index),
        "title": f"Book {index}",
        "primary_authors": [f"Author {index}"],
        "priority_label": "C",
        "independent_signal_count": 1,
        "russian_edition_status": "not found in Russian",
        "visible_risk_status": "no visible risk",
        "first_seen_date": added,
        "last_seen_date": added,
        "content_description": "Книга о том, как устроена повседневная жизнь небольшого города.",
        "source_evidence": [
            {
                "source_name": "Prize List",
                "source_family": "media/curated list",
                "source_url": "https://example.test/prize-list",
                "evidence_note": "Listed by the source.",
            }
        ],
        **fields,
    }


def _aliases(*indexes: int, **extra: Any) -> dict[str, Any]:
    """The alias table a run leaves for the books *indexes*: one alias and one metadata entry each."""
    return {
        "version": 1,
        "aliases": {_key(index): _id(index) for index in indexes},
        "candidates": {
            _id(index): {
                "candidate_id": _id(index),
                "canonical_identity_key": _key(index),
                "title": f"Book {index}",
                "primary_authors": [f"Author {index}"],
            }
            for index in indexes
        },
        **extra,
    }


def _write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def _state(tmp_path: Path, history: list[dict[str, Any]], **collections: Any) -> Path:
    state = tmp_path / "state"
    _write(state / "scouting-candidates.json", [])
    _write(state / "run-summary.json", {"run_date": RUN_DATE, "editor_facing_count": 0})
    indexes = [int(record["candidate_id"].removeprefix("candidate-"), 16) for record in history]
    collections.setdefault("candidate_identity_aliases", _aliases(*indexes))
    seed_state(state, candidate_history=history, **collections)
    return state


def _cli(capsys: pytest.CaptureFixture[str], *argv: Any) -> tuple[int, str]:
    capsys.readouterr()
    code = main([str(arg) for arg in argv])
    return code, capsys.readouterr().out


def _number_books(capsys: pytest.CaptureFixture[str], state: Path, *flags: str) -> tuple[int, str]:
    """``number-books`` on *state*; an apply renders the review there with a configuration of no sources."""
    config = state.parent / "review-config.json"
    if not config.exists():
        _write(config, {"sources": []})
    return _cli(capsys, "number-books", "--state-dir", state, "--config", config, *flags)


def _numbers(state: Path) -> dict[str, int]:
    """Each durable ID of the alias table that was given a number, with that number."""
    table = read_state(state, "candidate_identity_aliases")
    return {
        candidate_id: metadata["book_number"]
        for candidate_id, metadata in table["candidates"].items()
        if "book_number" in metadata
    }


def _render(state: Path, config: Path | None = None) -> None:
    with redirect_stdout(io.StringIO()):
        assert render_review(state, state, config_path=config) == 0


def _markdown_numbers(state: Path) -> dict[str, str]:
    """The ``#`` cell of each book in the Markdown review."""
    lines = [line for line in (state / "weekly-review.md").read_text(encoding="utf-8").splitlines()]
    table = [line for line in lines if line.startswith("| ")]
    header = [cell.strip() for cell in table[0].strip("|").split("|")]
    rows = [dict(zip(header, (cell.strip() for cell in line.strip("|").split("|")), strict=True)) for line in table[1:]]
    return {row["Название"]: row["#"] for row in rows}


def _html_numbers(state: Path) -> dict[str, str]:
    """The ``#`` span of each card of the HTML review, and the number it sorts by."""
    page = (state / "weekly-review.html").read_text(encoding="utf-8")
    found: dict[str, str] = {}
    for sort_number, number, title in re.findall(
        r'<details class="cand[^"]*" data-num="([^"]*)".*?<span class="num c-num">([^<]*)</span>'
        r'<span class="title-cell"><span class="title">([^<]*)</span>',
        page,
        flags=re.DOTALL,
    ):
        assert sort_number == number, title
        found[title] = number
    return found


def _cards(capsys: pytest.CaptureFixture[str], state: Path, *query: str) -> tuple[int, dict[str, Any]]:
    code, out = _cli(capsys, "review-cards", "--state-dir", state, *query)
    return code, json.loads(out)


def _card_numbers(capsys: pytest.CaptureFixture[str], state: Path) -> dict[str, Any]:
    _code, answer = _cards(capsys, state, "--page-size", "20")
    return {card["title"]: card["number"] for card in answer["cards"]}


def _shown(state: Path) -> dict[str, str]:
    """The number the Markdown review shows for each book; the HTML review agrees with it."""
    markdown = _markdown_numbers(state)
    assert _html_numbers(state) == markdown
    return markdown


# --- the one-time migration ---------------------------------------------------


def test_the_migration_numbers_books_by_first_seen_date_then_id_with_undated_books_last(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    history = [
        _record(5, "2026-10-01"),
        _record(3, "2026-09-01"),
        _record(2, ""),
        _record(4, "2026-10-01"),
        _record(1, "2026-11-01"),
    ]
    state = _state(tmp_path, history)

    code, out = _number_books(capsys, state, "--apply")

    assert code == 0
    assert "book_numbering=applied" in out
    assert _numbers(state) == {_id(3): 1, _id(4): 2, _id(5): 3, _id(1): 4, _id(2): 5}
    # Candidate History itself is not rewritten.
    assert read_state(state, "candidate_history") == sorted(history, key=lambda record: record["identity_key"])


def test_the_dry_run_prints_every_number_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _state(tmp_path, [_record(1, "2026-10-01"), _record(2, "2026-09-01")])
    before = state_snapshot(state)

    code, out = _number_books(capsys, state)

    assert code == 0
    assert state_snapshot(state) == before
    lines = out.splitlines()
    assert "book_numbering=dry-run" in lines
    assert "books_numbered=2" in lines
    assert [line.split()[:2] for line in lines if line.startswith("book_number=")] == [
        ["book_number=1", f"candidate_id={_id(2)}"],
        ["book_number=2", f"candidate_id={_id(1)}"],
    ]


def test_a_second_migration_gives_nothing_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _state(tmp_path, [_record(1, "2026-10-01"), _record(2, "2026-09-01")])
    assert _number_books(capsys, state, "--apply")[0] == 0
    before = state_snapshot(state)
    review_before = _review_files(state)

    code, out = _number_books(capsys, state, "--apply")

    assert code == 0
    assert "books_numbered=0" in out.splitlines()
    assert "review_rendered" not in out
    assert state_snapshot(state) == before
    assert _review_files(state) == review_before


def test_an_id_an_earlier_merge_retired_gets_no_number_of_its_own(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    table = _aliases(1, 2)
    table.update(version=2, redirects={_id(2): _id(1)}, durable_merges=[])
    table["candidates"][_id(2)]["redirect_to"] = _id(1)
    state = _state(tmp_path, [_record(1, "2026-10-01")], candidate_identity_aliases=table)

    assert _number_books(capsys, state, "--apply")[0] == 0

    assert _numbers(state) == {_id(1): 1}


def test_the_migration_refuses_during_a_weekly_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / ".git").mkdir()
    state = _state(tmp_path, [_record(1, "2026-10-01")])
    (tmp_path / GUARD_FILENAME).write_text(str(os.getppid()))
    before = state_snapshot(state)

    code, out = _number_books(capsys, state, "--apply")

    assert code == 6
    assert out.splitlines()[0] == "reason_code=weekly_run_in_progress"
    assert state_snapshot(state) == before


def _review_files(state: Path) -> dict[str, bytes | None]:
    """The rendered review and its cards snapshot as they are on disk; None for one not written."""
    paths = {
        "markdown": state / "weekly-review.md",
        "html": state / "weekly-review.html",
        "cards": review_cards.snapshot_path(state),
    }
    return {name: path.read_bytes() if path.exists() else None for name, path in paths.items()}


def test_an_apply_renders_the_review_with_the_numbers(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _state(tmp_path, [_record(1, "2026-10-02"), _record(2, "2026-10-01")])
    _render(state)
    assert _shown(state) == {"Book 1": "", "Book 2": ""}

    code, out = _number_books(capsys, state, "--apply")

    # No render-review call: the apply rendered the review and its cards.
    assert code == 0
    assert "review_rendered=true" in out.splitlines()
    assert _shown(state) == {"Book 1": "2", "Book 2": "1"}
    assert _card_numbers(capsys, state) == {"Book 1": 2, "Book 2": 1}


def test_the_dry_run_renders_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _state(tmp_path, [_record(1, "2026-10-02"), _record(2, "2026-10-01")])
    _render(state)
    before = _review_files(state)

    code, out = _number_books(capsys, state)

    assert code == 0
    assert "review_rendered" not in out
    assert _review_files(state) == before


def test_an_apply_whose_render_fails_keeps_the_numbers_and_says_the_review_was_not_rendered(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _state(tmp_path, [_record(1, "2026-10-02"), _record(2, "2026-10-01")])
    monkeypatch.setattr("autoscout.review_rendering.render_review", lambda *args, **kwargs: 1)

    code, out = _number_books(capsys, state, "--apply")

    assert code == 3
    assert {"review_rendered=false", "status=review_failed"} <= set(out.splitlines())
    assert _numbers(state) == {_id(2): 1, _id(1): 2}


# --- the numbers in the review -------------------------------------------------


def _numbered_state(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    """Books 1 to 4 numbered 1 to 4 by their dates, rendered once."""
    history = [_record(index, f"2026-10-0{index}") for index in (1, 2, 3, 4)]
    state = _state(tmp_path, history)
    assert _number_books(capsys, state, "--apply")[0] == 0
    return state


def test_the_markdown_html_and_cards_show_the_stored_number(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _numbered_state(tmp_path, capsys)

    _render(state)

    expected = {"Book 1": "1", "Book 2": "2", "Book 3": "3", "Book 4": "4"}
    assert _shown(state) == expected
    assert _card_numbers(capsys, state) == {title: int(number) for title, number in expected.items()}


def test_a_book_without_a_stored_number_shows_an_empty_cell_not_its_place(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _state(tmp_path, [_record(1, "2026-10-01"), _record(2, "2026-10-02")])

    _render(state)

    assert _shown(state) == {"Book 1": "", "Book 2": ""}
    assert _card_numbers(capsys, state) == {"Book 1": None, "Book 2": None}


def test_a_number_stays_when_new_fit_scores_reorder_the_review(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    history = [_record(index, "2026-10-01") for index in (1, 2, 3)]
    state = _state(tmp_path, history)
    assert _number_books(capsys, state, "--apply")[0] == 0
    config = tmp_path / "config.json"
    _write(config, {"sources": [], "editorial_fit_ordering": True})

    def scores(*fits: float) -> None:
        records = [
            {
                "identity_key": _key(index),
                "candidate_id": _id(index),
                "status": "scored",
                "components": {"fit": {"expected": fit / 4, "expected_level": fit}},
            }
            for index, fit in zip((1, 2, 3), fits, strict=True)
        ]
        _write(
            fit_scores.shadow_dir(state) / f"scores-{RUN_DATE}.json",
            {
                "artifact_type": fit_scores.SCORES_ARTIFACT_TYPE,
                "question_set_version": fit_scores.QUESTION_SET_VERSION,
                "run_date": RUN_DATE,
                "records": records,
            },
        )

    scores(1.0, 2.0, 3.0)
    _render(state, config)
    first = list(_markdown_numbers(state).items())
    scores(3.0, 2.0, 1.0)
    _render(state, config)
    second = list(_markdown_numbers(state).items())

    # The order follows the scores; each book keeps its number.
    assert [title for title, _number in first] == ["Book 3", "Book 2", "Book 1"]
    assert [title for title, _number in second] == ["Book 1", "Book 2", "Book 3"]
    assert dict(first) == dict(second) == {"Book 1": "1", "Book 2": "2", "Book 3": "3"}


def test_a_number_stays_when_another_book_is_hidden(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _numbered_state(tmp_path, capsys)
    _render(state)
    before = _shown(state)

    code, _out = _cli(capsys, "record-visibility", "--state-dir", state, "--identity-key", _key(2), "--action", "hide")
    assert code == 0
    _render(state)

    assert _shown(state) == {title: number for title, number in before.items() if title != "Book 2"}


def _merge(capsys: pytest.CaptureFixture[str], tmp_path: Path, state: Path, survivor: int, retired: int) -> None:
    correction = tmp_path / f"merge-{survivor}-{retired}.json"
    _write(
        correction,
        {
            "source_identity_keys": [_key(survivor), _key(retired)],
            "canonical": {
                "identity_key": _key(survivor),
                "title": f"Book {survivor}",
                "primary_authors": [f"Author {survivor}"],
            },
        },
    )
    code, out = _cli(capsys, "merge-candidate-identity", "--state-dir", state, "--correction-file", correction)
    assert code == 0, out
    assert f"retired_candidate_id={_id(retired)}" in out.splitlines()


def test_a_number_stays_when_two_other_books_are_merged(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _numbered_state(tmp_path, capsys)
    _render(state)
    before = _shown(state)

    _merge(capsys, tmp_path, state, survivor=3, retired=4)
    _render(state)

    after = _shown(state)
    assert (after["Book 1"], after["Book 2"]) == (before["Book 1"], before["Book 2"])


def test_the_survivor_of_a_merge_shows_the_lower_number_and_the_other_looks_up_to_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)

    # Book 4 survives and Book 2 is retired: the survivor takes the lower number 2.
    _merge(capsys, tmp_path, state, survivor=4, retired=2)
    _render(state)

    assert _shown(state) == {"Book 1": "1", "Book 3": "3", "Book 4": "2"}
    for number in ("2", "4"):
        code, answer = _cards(capsys, state, "--number", number)
        assert code == 0
        assert (answer["status"], [card["title"] for card in answer["cards"]]) == ("ok", ["Book 4"]), number
    assert _cards(capsys, state, "--number", "4")[1]["redirected_from_number"] == 4
    assert "redirected_from_number" not in _cards(capsys, state, "--number", "2")[1]


def _pw_backfill_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    """The staged PW rows, their prepared descriptions and the configuration of one archive backfill."""
    row = PW_ROW
    stage, descriptions, config = tmp_path / "stage.json", tmp_path / "descriptions.json", tmp_path / "pw.json"
    _write(stage, {"schema_version": 1, "year": 2026, "rows": [row], "issues": [{"issue_date": row["issue_date"]}]})
    _write(
        descriptions,
        {
            "schema_version": 1,
            "descriptions": {
                row["isbn13"]: {
                    "isbn13": row["isbn13"],
                    "title": row["title"],
                    "primary_authors": row["primary_authors"],
                    "issue_date": row["issue_date"],
                    "review_sha256": "a" * 64,
                    "content_description": PW_DESCRIPTION,
                }
            },
        },
    )
    _write(
        config,
        {
            "sources": [
                {
                    "name": "Publishers Weekly Nonfiction Reviews",
                    "contract_family": "pw-issue-pdf",
                    "family": "media/curated list",
                    "url": "https://www.publishersweekly.com/pw/reviews/",
                }
            ]
        },
    )
    return stage, descriptions, config


def test_an_archive_backfill_with_older_dates_keeps_every_number_and_numbers_its_books_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _numbered_state(tmp_path, capsys)
    _render(state)
    before = _shown(state)
    stage, descriptions, config = _pw_backfill_inputs(tmp_path)
    monkeypatch.setattr("autoscout.pw_history_backfill.render_review", lambda *args, **kwargs: 0)

    applied = backfill_pw_history(stage, descriptions, config, state, state, apply=True)

    assert (applied["status"], applied["added"]) == ("applied", 1)
    _render(state)
    after = _shown(state)
    # The backfilled book is dated before every other one, yet takes the next number.
    assert after.pop("An Invented Coast") == "5"
    assert after == before


def test_an_archive_backfill_apply_refuses_during_a_weekly_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".git").mkdir()
    state = _numbered_state(tmp_path, capsys)
    stage, descriptions, config = _pw_backfill_inputs(tmp_path)
    (tmp_path / GUARD_FILENAME).write_text(str(os.getppid()))
    before = state_snapshot(state)
    argv = ["backfill-pw-history", "--staged", stage, "--descriptions", descriptions, "--config", config]
    argv += ["--state-dir", state, "--output-dir", state, "--apply"]
    monkeypatch.setattr(sys, "argv", [str(arg) for arg in argv])
    capsys.readouterr()

    code = pw_history_backfill.main()

    assert code == 6
    assert json.loads(capsys.readouterr().out) == {"status": "blocked", "reason_code": "weekly_run_in_progress"}
    assert state_snapshot(state) == before


# --- numbers of the books a run adds --------------------------------------------


def _run_with_new_book(tmp_path: Path, capsys: pytest.CaptureFixture[str], state: Path) -> None:
    mentions = tmp_path / "mentions.json"
    _write(
        mentions,
        {
            "mentions": [
                {
                    "title": "The New Arrival",
                    "primary_authors": ["Nova Writer"],
                    "source_url": "https://example.test/media/new-arrival",
                    "source_check_date": RUN_DATE,
                    "signal_type": "media/curated list",
                    "signal_strength": "major media list",
                    "evidence_note": "Included in an open media list as adult nonfiction.",
                    "candidate_category": "history",
                    "russian_edition_status": "not found in Russian",
                    "visible_risk_status": "no visible risk",
                }
            ]
        },
    )
    config = tmp_path / "run.json"
    _write(
        config,
        {
            "run_date": RUN_DATE,
            "sources": [
                {
                    "name": "Recorded Media List",
                    "family": "media/curated list",
                    "url": "https://example.test/media",
                    "access_status": "open",
                    "extraction_method": "recorded",
                    "check_frequency": "weekly",
                    "language": "en",
                    "notes": "Recorded source mention trial data.",
                    "recorded_mentions_files": [str(mentions)],
                }
            ],
        },
    )
    code, out = _cli(capsys, "run-mvp", "--config", config, "--output-dir", tmp_path / "run", "--state-dir", state)
    assert code == 0, out


def _new_book_number(state: Path) -> int:
    record = next(record for record in read_state(state, "candidate_history") if record["title"] == "The New Arrival")
    return _numbers(state)[record["candidate_id"]]


def test_a_new_book_of_a_run_gets_the_next_number(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _numbered_state(tmp_path, capsys)

    _run_with_new_book(tmp_path, capsys, state)

    assert _new_book_number(state) == 5
    assert {_id(index): index for index in (1, 2, 3, 4)}.items() <= _numbers(state).items()


def test_a_new_book_follows_the_highest_number_after_that_book_was_merged_away(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)
    _merge(capsys, tmp_path, state, survivor=1, retired=4)

    _run_with_new_book(tmp_path, capsys, state)

    assert _new_book_number(state) == 5


def test_a_new_book_follows_the_highest_number_after_that_book_was_hidden(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)
    assert (
        _cli(capsys, "record-visibility", "--state-dir", state, "--identity-key", _key(4), "--action", "hide")[0] == 0
    )

    _run_with_new_book(tmp_path, capsys, state)

    assert _new_book_number(state) == 5


def test_a_run_before_the_migration_gives_no_number(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _state(tmp_path, [_record(1, "2026-10-01")])

    _run_with_new_book(tmp_path, capsys, state)

    assert _numbers(state) == {}


def test_a_book_the_identity_migration_gives_a_new_durable_id_gets_the_next_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)
    # A legacy record from before durable IDs: the migration gives it one.
    legacy = {key: value for key, value in _record(9, "2026-09-01").items() if key != "candidate_id"}
    seed_state(state, candidate_history=[*read_state(state, "candidate_history"), legacy])
    before = _numbers(state)

    code, out = _cli(capsys, "migrate-candidate-history", "--state-dir", state, "--apply")

    assert code == 0, out
    legacy_id = next(
        record["candidate_id"] for record in read_state(state, "candidate_history") if record["title"] == "Book 9"
    )
    assert legacy_id not in before
    assert _numbers(state) == {**before, legacy_id: 5}


# --- looking a number up ---------------------------------------------------------


def test_review_cards_report_an_unknown_or_invalid_number(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = _numbered_state(tmp_path, capsys)
    _render(state)

    code, answer = _cards(capsys, state, "--number", "99")
    assert (code, answer["status"], answer["cards"]) == (0, "not_found", [])
    code, answer = _cards(capsys, state, "--number", "3")
    assert [card["title"] for card in answer["cards"]] == ["Book 3"]
    code, answer = _cards(capsys, state, "--number", "three")
    assert (code, answer["status"], answer["reason_code"]) == (2, "refused", "number_invalid")
    code, answer = _cards(capsys, state, "--number", "3", "--search", "Book")
    assert (code, answer["status"], answer["reason_code"]) == (2, "refused", "number_with_other_criteria")


def _resolve(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, state: Path, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    path = tmp_path / "rows.json"
    _write(path, rows)
    _code, out = _cli(capsys, "resolve-review-rows", "--state-dir", state, "--rows", path)
    return json.loads(out)["results"]


def test_a_returned_row_with_only_a_number_resolves_to_that_book(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)
    _merge(capsys, tmp_path, state, survivor=1, retired=3)

    found, retired, unknown = _resolve(capsys, tmp_path, state, [{"#": "2"}, {"#": "3"}, {"#": "99"}])

    assert (found["status"], found["matched_by"], found["candidate"]["title"]) == (
        "resolved",
        "review_number",
        "Book 2",
    )
    assert (retired["status"], retired["candidate"]["title"]) == ("resolved", "Book 1")
    assert "retired_review_number" in retired["warnings"]
    assert unknown["status"] == "not_found"
    assert "review_number_not_found" in unknown["warnings"]


def test_a_returned_row_whose_number_and_title_name_different_books_is_ambiguous(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)

    (result,) = _resolve(capsys, tmp_path, state, [{"#": "2", "Название": "Book 3"}])

    assert result["status"] == "ambiguous"
    assert "review_number_and_title_disagree" in result["warnings"]
    assert sorted(alternative["title"] for alternative in result["alternatives"]) == ["Book 2", "Book 3"]


def test_a_returned_rows_number_and_title_that_agree_resolve_and_an_id_still_wins(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)

    agreeing, by_id, unknown_number = _resolve(
        capsys,
        tmp_path,
        state,
        [
            {"#": "2", "Название": "Book 2"},
            {"#": "2", "candidate_id": _id(3)},
            {"#": "99", "Название": "Book 4"},
        ],
    )

    assert (agreeing["status"], agreeing["candidate"]["title"]) == ("resolved", "Book 2")
    assert (by_id["status"], by_id["matched_by"], by_id["candidate"]["title"]) == ("resolved", "durable_id", "Book 3")
    assert "review_number_differs" in by_id["warnings"]
    # An older review's # is the row's place: an unknown number never hides the title.
    assert (unknown_number["status"], unknown_number["candidate"]["title"]) == ("resolved", "Book 4")


def _two_books_titled_home(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    """Two books titled "Home": #1 by Anna A, #2 by Boris B."""
    history = [
        _record(5, "2026-10-01", identity_key="home|anna a", title="Home", primary_authors=["Anna A"]),
        _record(6, "2026-10-02", identity_key="home|boris b", title="Home", primary_authors=["Boris B"]),
    ]
    state = _state(tmp_path, history)
    assert _number_books(capsys, state, "--apply")[0] == 0
    assert _numbers(state) == {_id(5): 1, _id(6): 2}
    return state


def test_a_returned_row_whose_author_names_another_book_than_its_number_is_ambiguous(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _two_books_titled_home(tmp_path, capsys)

    with_title, author_only = _resolve(
        capsys,
        tmp_path,
        state,
        [{"#": "1", "Название": "Home", "Автор": "Boris B"}, {"#": "1", "Автор": "Boris B"}],
    )

    for result in (with_title, author_only):
        assert result["status"] == "ambiguous"
        assert result["matched_by"] == "review_number+author"
        assert "review_number_and_author_disagree" in result["warnings"]
        assert sorted(alternative["author_display"] for alternative in result["alternatives"]) == [
            "Anna A",
            "Boris B",
        ]


def test_a_returned_row_whose_title_and_author_agree_with_its_number_resolves_by_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _two_books_titled_home(tmp_path, capsys)

    agreeing, title_only = _resolve(
        capsys,
        tmp_path,
        state,
        [{"#": "1", "Название": "Home", "Автор": "Anna A"}, {"#": "1", "Название": "Home"}],
    )

    for result in (agreeing, title_only):
        assert (result["status"], result["matched_by"]) == ("resolved", "review_number")
        assert result["candidate"]["author_display"] == "Anna A"


def test_a_returned_row_whose_id_names_no_book_does_not_use_its_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)
    unknown_id = "candidate-ffffffffffffffffffffffff"

    id_only, with_title = _resolve(
        capsys,
        tmp_path,
        state,
        [{"candidate_id": unknown_id, "#": "3"}, {"candidate_id": unknown_id, "#": "3", "Название": "Book 2"}],
    )

    assert id_only["status"] == "not_found"
    assert id_only["warnings"] == ["durable_id_not_found", "review_number_not_used_id_not_found"]
    # The title still resolves the row, as it did before book numbers.
    assert (with_title["status"], with_title["matched_by"], with_title["candidate"]["title"]) == (
        "resolved",
        "title",
        "Book 2",
    )


def test_a_number_too_long_to_be_a_book_number_is_invalid_and_the_other_rows_still_resolve(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = _numbered_state(tmp_path, capsys)
    _render(state)
    huge = "9" * 5000

    code, answer = _cards(capsys, state, "--number", huge)
    assert (code, answer["status"], answer["reason_code"]) == (2, "refused", "number_invalid")

    too_long, ordinary = _resolve(capsys, tmp_path, state, [{"#": huge}, {"#": "2"}])
    assert too_long["status"] == "not_found"
    assert "review_number_invalid" in too_long["warnings"]
    assert (ordinary["status"], ordinary["candidate"]["title"]) == ("resolved", "Book 2")

"""Issue #1268: Magnesia Litera between editions, and its list states.

From 2026-11-29 the homepage shows the call for entries to the 2027 edition
and the run reported a page that had changed its shape. The heading the source
expected was also wrong: it names the book of the year, so it appears only with
the winners in May, and the longlist would be missed from the nominations on.

These tests pin what the configuration says about six real states of the page.
The call for entries is a named skip. The nominations and the winners are
collected. A list state whose longlist cannot be grounded fails visibly.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autoscout.config import resolve_weekly_portfolio
from autoscout.json_io import read_json
from autoscout.source_collection import prepare_codex_extraction_worklist
from autoscout.source_page_identity import between_editions_reason
from autoscout.source_page_identity import exact_book_list_mention_is_grounded
from autoscout.source_page_identity import validate_between_editions_declaration
from autoscout.source_page_identity import validate_page_shape

ROOT = Path(__file__).resolve().parents[1]
PILOT_PATH = ROOT / "configs" / "current-weekly-pilot.json"
FIXTURES = ROOT / "tests" / "fixtures" / "issue-1268-magnesia"
SOURCE_NAME = "Magnesia Litera 2026 — Naučná literatura a Publicistika"
SOURCE_URL = "https://www.magnesia-litera.cz/"
LIST_HEADING = "NF IOCB Tech Litera za naučnou literaturu"
CALL_HEADING = "Přihláška do soutěže"
LONGLIST_MARKER = "Porota dále doporučuje:"

CALL_PAGES = ("call-for-entries-2026-02-01.html", "call-for-entries-2026-11-29.html")
LIST_PAGES = ("nominations-2026-04-13.html", "winners-2026-05-11.html")
UNGROUNDABLE_PAGES = ("broader-nominations-2026-03-03.html", "rebuilt-archive-2026.html")

HEADING_MISSING = f"page shape validation failed: expected page heading '{LIST_HEADING}' not found"
MARKER_MISSING = f"page shape validation failed: expected visible markers not found: {LONGLIST_MARKER}"


def _source() -> dict[str, Any]:
    merged = resolve_weekly_portfolio(read_json(PILOT_PATH), PILOT_PATH)
    return dict(next(source for source in merged["sources"] if source.get("name") == SOURCE_NAME))


def _page(name: str) -> dict[str, Any]:
    return {
        "source_url": SOURCE_URL,
        "source_page": SOURCE_URL,
        "resolved_url": SOURCE_URL,
        "html": (FIXTURES / name).read_text(encoding="utf-8"),
    }


def test_the_declaration_is_complete() -> None:
    source = _source()
    assert source["active"] is True
    assert source["expected_page_heading"] == LIST_HEADING
    assert source["between_editions_page_heading"] == CALL_HEADING
    assert source["between_editions_reason"].strip()
    assert source["expected_visible_markers"] == [LONGLIST_MARKER]
    assert validate_between_editions_declaration(source) == ""


# ── What each page state is ─────────────────────────────────────────────────


@pytest.mark.parametrize("name", CALL_PAGES)
def test_the_call_for_entries_is_between_editions(name: str) -> None:
    source = _source()
    assert validate_page_shape(source, _page(name)) == HEADING_MISSING
    assert between_editions_reason(source, _page(name)) == source["between_editions_reason"]


@pytest.mark.parametrize("name", LIST_PAGES)
def test_a_list_page_validates_and_is_not_between_editions(name: str) -> None:
    source = _source()
    assert validate_page_shape(source, _page(name)) == ""
    assert between_editions_reason(source, _page(name)) == ""


@pytest.mark.parametrize("name", LIST_PAGES)
def test_a_longlist_book_grounds_on_a_list_page(name: str) -> None:
    assert exact_book_list_mention_is_grounded(
        _page(name)["html"],
        SOURCE_URL,
        title="Labyrint bolesti",
        authors=["Pavel Kolář"],
        evidence_url=SOURCE_URL + "kniha/labyrint-bolesti/",
    )


@pytest.mark.parametrize("name", UNGROUNDABLE_PAGES)
def test_a_list_page_without_a_visible_longlist_fails_naming_the_marker(name: str) -> None:
    source = _source()
    assert validate_page_shape(source, _page(name)) == MARKER_MISSING
    assert between_editions_reason(source, _page(name)) == ""


@pytest.mark.parametrize("name", LIST_PAGES + UNGROUNDABLE_PAGES)
def test_the_current_edition_wins_when_both_headings_appear(name: str) -> None:
    source = _source()
    page = _page(name)
    verdict = validate_page_shape(source, page)
    page["html"] = page["html"].replace("<main>", f"<main><h2>{CALL_HEADING}</h2>", 1)
    assert CALL_HEADING in page["html"]
    assert between_editions_reason(source, page) == ""
    assert validate_page_shape(source, page) == verdict


def test_a_page_showing_neither_heading_fails() -> None:
    source = _source()
    page = {"html": f"<h1>Údržba webu</h1><p>{CALL_HEADING}</p><p>{LIST_HEADING}</p><p>{LONGLIST_MARKER}</p>"}
    assert between_editions_reason(source, page) == ""
    assert validate_page_shape(source, page) == HEADING_MISSING


# ── What the run records ────────────────────────────────────────────────────


def _worklist(tmp_path: Path, page: dict[str, Any]) -> Any:
    page_path = tmp_path / "page.json"
    page_path.write_text(json.dumps({"source_name": SOURCE_NAME, **page}), encoding="utf-8")
    source = _source()
    source["source_page_fixture_file"] = str(page_path)
    source["extraction_response_file"] = str((PILOT_PATH.parent / source["extraction_response_file"]).resolve())
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"run_date": "2026-11-29", "sources": [source]}), encoding="utf-8")
    return prepare_codex_extraction_worklist(config_path, tmp_path / "out", "2026-11-29")


@pytest.mark.parametrize("name", CALL_PAGES)
def test_the_run_records_a_named_skip_and_requests_no_extraction(tmp_path: Path, name: str) -> None:
    worklist = _worklist(tmp_path, _page(name))

    assert worklist.work_items == []
    assert worklist.failed_source_count == 0
    assert worklist.skipped_source_count == 1
    run = worklist.source_runs[0]
    assert run["status"] == "skipped"
    assert run["reason"] == "between editions: " + _source()["between_editions_reason"]
    assert run["debug_metadata"]["safe_failure_status"] == "between_editions"
    assert not list((tmp_path / "out").glob("codex-capture-*.json"))


@pytest.mark.parametrize("name", LIST_PAGES)
def test_the_run_collects_a_list_page(tmp_path: Path, name: str) -> None:
    worklist = _worklist(tmp_path, _page(name))

    assert [run["status"] for run in worklist.source_runs] == ["codex-captured"]
    assert len(worklist.work_items) == 1


@pytest.mark.parametrize("name", UNGROUNDABLE_PAGES)
def test_the_run_fails_a_list_page_without_a_visible_longlist(tmp_path: Path, name: str) -> None:
    worklist = _worklist(tmp_path, _page(name))

    assert worklist.work_items == []
    run = worklist.source_runs[0]
    assert run["status"] == "failed"
    assert MARKER_MISSING in run["reason"]

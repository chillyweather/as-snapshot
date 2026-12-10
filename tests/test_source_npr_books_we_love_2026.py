"""Onboarding #1337 source-specific replay contract for NPR Books We Love 2026.

The json-book-list family battery in tests/test_json_book_list.py covers the
declaration, the refusals, prose stripping and code extraction on synthetic
files. This file pins what is particular to this source: NPR's two JSON files
on apps.npr.org, its tag filter for adult nonfiction (94 of 389 records on
2026-12-06), its author strings, and an annual list whose next edition is a
year-specific JSON file.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autoscout import json_book_list
from autoscout.config import load_validated_config
from autoscout.source_collection import SourceCollection

ROOT = Path(__file__).resolve().parents[1]
NAME = "NPR Books We Love 2026"
URL = "https://apps.npr.org/best-books/#tags=nonfiction&view=covers&year=2026"
CONFIGS = (
    "current-weekly-portfolio.json",
    "current-weekly-pilot.json",
    "current-weekly-pilot-live.json",
    "current-weekly-live.json",
)
# Review text, reviewer names, cover and links are in NPR's detail file; none may be retained.
PROSE_KEYS = {"text", "reviewers", "reviewer", "image", "links", "cover"}


def _source(config_name: str = "current-weekly-pilot.json") -> dict[str, Any]:
    return next(
        source for source in load_validated_config(ROOT / "configs" / config_name)["sources"] if source["name"] == NAME
    )


def _page(source: dict[str, Any]) -> dict[str, Any]:
    page: dict[str, Any] = json.loads(
        (ROOT / "configs" / source["source_page_fixture_file"]).read_text(encoding="utf-8")
    )
    return page


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


def test_source_declares_the_two_files_its_filter_and_annual_edition_in_all_four_configs() -> None:
    for filename in CONFIGS:
        source = _source(filename)
        assert source["url"] == URL
        assert source["language"] == "en"
        assert source["contract_family"] == "json-book-list"
        # Only the JSON files on apps.npr.org are read; www.npr.org is never requested (#1337).
        assert source["json_book_list_index_url"] == "https://apps.npr.org/best-books/2026.json"
        assert source["json_book_list_detail_url"] == "https://apps.npr.org/best-books/2026-detail.json"
        assert source["json_book_list_include_tags"] == ["nonfiction"]
        assert source["json_book_list_exclude_tags"] == [
            "kids’ books",
            "young adult",
            "cookbooks & food",
            "comics & graphic novels",
        ]
        # 389 records and 94 books on 2026-12-06; fewer than these fails the source by name.
        assert source["json_book_list_min_records"] == 380
        assert source["json_book_list_min_books"] == 88
        # The detail file was 656832 bytes.
        assert source["json_book_list_max_response_bytes"] == 1_000_000
        assert source["expected_page_heading"] == "https://apps.npr.org/best-books/2026.json [nonfiction]"
        assert source["check_frequency"] == "annual"
        assert source["url_stability"].startswith("year-specific")
        edition = source["annual_edition"]
        assert edition["edition_year"] == 2026
        assert edition["tracked_stage"] == "list"
        assert edition["next_edition_url"].replace("{year}", "2027") == "https://apps.npr.org/best-books/2027.json"


def test_replay_fixture_keeps_the_whole_filtered_list_and_no_review_prose() -> None:
    source = _source()
    page = _page(source)
    bundle = page["json_book_list_evidence"]
    assert bundle["index"]["record_count"] == 389
    assert not _keys(bundle) & PROSE_KEYS
    rows = json_book_list.validate_bundle(bundle, source)
    assert len(rows) == 94
    assert len({row["isbn"] for row in rows}) == 94
    assert all(row["evidence_url"] == URL for row in rows)


def test_npr_author_strings_keep_only_the_primary_authors() -> None:
    rows = {
        row["title"]: row
        for row in json_book_list.validate_bundle(_page(_source())["json_book_list_evidence"], _source())
    }
    expected = {
        "Dad Brain: The New Science of Fatherhood and How It Shapes Men's Lives": ["Darby Saxbe"],
        "A Hymn to Life: Shame Has to Change Sides": ["Gisèle Pelicot"],
        "You've Been Pooping All Wrong: How to Make Your Bowel Movements a Joy": ["Trisha Pasricha"],
        "Living, Together: Reimagining Community in the Age of Disconnection": ["Samantha Paige Rosen"],
        "How to Win a Trade War: An Optimistic Guide to an Anxious Global Economy": ["Soumaya Keynes", "Chad P. Bown"],
        "Abandoning a Cat: A Personal Story": ["Haruki Murakami"],
    }
    assert {title: rows[title]["primary_authors"] for title in expected} == expected


def test_replay_collects_the_three_representative_books(tmp_path: Path) -> None:
    source = _source()
    result = SourceCollection(ROOT / "configs/current-weekly-pilot.json", tmp_path, "2026-12-06").collect([source])
    assert [run["status"] for run in result.source_runs] == ["collected"], result.source_runs
    assert [(mention["title"], mention["primary_authors"], mention["isbn"]) for mention in result.source_mentions] == [
        ("The Mixed Marriage Project: A Memoir of Love, Race, and Family", ["Dorothy Roberts"], "9781668068380"),
        (
            "Dad Brain: The New Science of Fatherhood and How It Shapes Men's Lives",
            ["Darby Saxbe"],
            "9781250387523",
        ),
        (
            "Like, Follow, Subscribe: Influencer Kids and the Cost of a Childhood Online",
            ["Fortesa Latifi"],
            "9781668080504",
        ),
    ]
    assert all(mention["source_url"] == URL and mention["evidence_url"] == URL for mention in result.source_mentions)


def _weekly_artifact(tmp_path: Path, entries: list[dict[str, Any]]) -> tuple[bool, str | None]:
    """Validate a weekly extraction artifact of the NPR capture holding *entries*, new and resumed.

    The new artifact's diagnostic and the resume check must agree (review round 2, finding 1).
    """
    import hashlib

    from autoscout.codex_recovery import ProductionCodexAdapter
    from autoscout.observed_extraction import validate_extraction_artifact
    from autoscout.source_metadata import portable_source_metadata

    source = _source()
    capture_path = tmp_path / "capture.json"
    capture_path.write_text(json.dumps(json_book_list.page_data(_page(source)["json_book_list_evidence"], source)))
    item = {
        "source_name": NAME,
        "source_url": URL,
        "operation_id": "operation-1",
        "capture_sha256": hashlib.sha256(capture_path.read_bytes()).hexdigest(),
        "source_metadata": portable_source_metadata(source),
    }
    artifact = tmp_path / "extraction.json"
    artifact.write_text(json.dumps({key: item[key] for key in item if key != "source_metadata"} | {"entries": entries}))
    observation = validate_extraction_artifact(artifact, {**item, **source}, capture_path)
    reused = ProductionCodexAdapter.validate_extraction_artifact(artifact, {**item, **source}, capture_path)
    assert reused == observation.valid, (reused, observation)
    return observation.valid, observation.diagnostic_class


def test_a_weekly_artifact_is_complete_only_with_every_one_of_the_94_books(tmp_path: Path) -> None:
    source = _source()
    page = json_book_list.page_data(_page(source)["json_book_list_evidence"], source)
    entries = json_book_list.extraction_entries(page, source)
    assert len(entries) == 94
    assert _weekly_artifact(tmp_path, entries) == (True, None)
    # One correct book of 94 is not the list (review round 1, finding 2).
    assert _weekly_artifact(tmp_path, entries[:1]) == (False, "incomplete_extraction")
    assert _weekly_artifact(tmp_path, entries[:93]) == (False, "incomplete_extraction")
    assert _weekly_artifact(tmp_path, [*entries[:93], entries[0]]) == (False, "incomplete_extraction")
    renamed = [{**entries[0], "title": "Another Book"}, *entries[1:]]
    assert _weekly_artifact(tmp_path, renamed) == (False, "incomplete_extraction")
    # All 94 books, but the collector would drop one that lacks a required field.
    no_note = [{key: value for key, value in entries[0].items() if key != "evidence_note"}, *entries[1:]]
    assert _weekly_artifact(tmp_path, no_note) == (False, "incomplete_extraction")
    # ... or one the mention check refuses.
    wrong_category = [{**entries[0], "candidate_category": "fiction"}, *entries[1:]]
    assert _weekly_artifact(tmp_path, wrong_category) == (False, "incomplete_extraction")
    # A refused entry beside the full list leaves the full list kept.
    assert _weekly_artifact(tmp_path, [*entries, no_note[0]]) == (True, None)


def test_the_annual_audit_never_fetches_or_keeps_the_json_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Review round 2, finding 3: the audit's plain GET would follow a redirect and keep whole bodies."""
    from datetime import date

    from autoscout.annual_rollover_command import run_audit_command

    requested: list[str] = []

    def fetcher_factory(_source: Any) -> Any:
        def fetch(request: Any) -> Any:
            requested.append(request.url)
            raise AssertionError("the annual audit requested a page of a JSON book list")

        return fetch

    # In the 2026 window, and once the 2027 window has opened.
    for today in (date(2026, 12, 6), date(2027, 11, 20)):
        keep = tmp_path / f"keep-{today.isoformat()}"
        run_audit_command(
            ROOT / "configs" / "current-weekly-pilot.json",
            today=today,
            live=True,
            keep_evidence=keep,
            source_name=NAME,
            fetcher_factory=fetcher_factory,
        )
        output = capsys.readouterr().out
        assert "annual_audit_live_requests=0" in output
        assert "reason=json-book-list-page-evidence-refused" in output
        kept = [json.loads(path.read_text(encoding="utf-8")) for path in keep.glob("*.json")]
        assert kept and all(document["observations"] == [] for document in kept), kept
    assert requested == []

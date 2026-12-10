"""Onboarding #1303 source-specific replay contract for Kirkus Best Nonfiction 2026.

The shared exact-book-list battery in tests/test_exact_book_list_source_contract.py
covers grounding, metadata safety, replay behavior and four-config parity. This
file pins what is particular to this source: it is the first exact book list read
as a declared run of numbered pages (#1306), 12 pages of the 100-book list, and an
annual list whose next edition has a year-specific URL.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from autoscout.config import load_validated_config
from autoscout.list_page_run import captured_pages
from autoscout.list_page_run import run_book_link_count
from autoscout.source_collection import SourceCollection

ROOT = Path(__file__).resolve().parents[1]
NAME = "Kirkus Best Nonfiction 2026"
URL = "https://www.kirkusreviews.com/best-of/2026/nonfiction/books/"
CONFIGS = (
    "current-weekly-portfolio.json",
    "current-weekly-pilot.json",
    "current-weekly-pilot-live.json",
    "current-weekly-live.json",
)


def _source(config_name: str = "current-weekly-pilot.json") -> dict[str, Any]:
    return next(
        source for source in load_validated_config(ROOT / "configs" / config_name)["sources"] if source["name"] == NAME
    )


def _page(source: dict[str, Any]) -> dict[str, Any]:
    return json.loads((ROOT / "configs" / source["source_page_fixture_file"]).read_text(encoding="utf-8"))


def test_source_declares_its_page_run_and_annual_edition_in_all_four_configs() -> None:
    for filename in CONFIGS:
        source = _source(filename)
        assert source["url"] == URL
        assert source["language"] == "en"
        assert source["metadata_exact_book_list"] is True
        assert source["expected_page_heading"] == "Best Nonfiction Books of the Year"
        # Kirkus asks for 10 seconds between requests; the list has 12 pages, so 14 leaves room for the stop page.
        assert source["list_page_query_param"] == "page"
        assert source["list_page_max_pages"] == 14
        assert source["list_page_request_delay_seconds"] == 10
        assert source["list_page_book_link_pattern"] == "^/book-reviews/"
        # The list publishes 100 books; a run linking fewer fails the source by name (#1316).
        assert source["list_page_expected_books"] == 100
        assert source["check_frequency"] == "annual"
        assert source["url_stability"].startswith("year-specific")
        edition = source["annual_edition"]
        assert edition["edition_year"] == 2026
        assert edition["tracked_stage"] == "list"
        assert edition["next_edition_url"].replace("{year}", "2027") == (
            "https://www.kirkusreviews.com/best-of/2027/nonfiction/books/"
        )


def test_replay_fixture_keeps_every_page_of_the_run() -> None:
    source = _source()
    page = _page(source)
    # captured_pages refuses a cut run, a page off its own URL and a page without the list heading.
    pages = captured_pages(page, source)
    assert [captured["source_page"] for captured in pages] == [URL] + [f"{URL}?page={n}" for n in range(2, 13)]
    # Page 1 listed 9 books before it was minimised to its samples; the fixture keeps their links
    # as page 1 linked them, URLs only, so the run read 100 distinct books (#1316).
    assert page["list_page_run_end"] == {
        "stop_page": 13,
        "stop_kind": "wrap",
        "minimised_first_page_book_links": [
            f"https://www.kirkusreviews.com/book-reviews/{path}/"
            for path in (
                "aziz-abu-sarah/the-future-is-peace",
                "liaquat-ahamed/1873",
                "brian-alexander/the-mayor",
                "danielle-allen/radical-duke",
                "cristin-okeefe-aptowicz/the-ballad-of-the-fugitive-william-parker",
                "rachel-aviv/you-wont-get-free-of-it",
                "anna-badkhen/to-see-beyond",
                "rhae-lynn-barnes/darkology",
                "peter-bergen/all-the-presidents-wars",
            )
        ],
    }
    # Page 1 keeps the three representative entries; pages 2 to 12 keep all of theirs, 9 each and 1 on page 12.
    assert run_book_link_count(page, source) == 3 + 10 * 9 + 1


def test_replay_collects_the_three_representative_books(tmp_path: Path) -> None:
    source = _source()
    result = SourceCollection(ROOT / "configs/current-weekly-pilot.json", tmp_path, "2026-12-04").collect([source])
    assert [run["status"] for run in result.source_runs] == ["collected"], result.source_runs
    assert [(mention["title"], mention["primary_authors"]) for mention in result.source_mentions] == [
        ("THE FUTURE IS PEACE", ["Aziz Abu Sarah & Maoz Inon"]),
        ("1873", ["Liaquat Ahamed"]),
        ("THE MAYOR", ["Brian Alexander"]),
    ]
    assert all(mention["source_url"] == URL for mention in result.source_mentions)
    assert all(
        mention["evidence_url"].startswith("https://www.kirkusreviews.com/book-reviews/")
        for mention in result.source_mentions
    )

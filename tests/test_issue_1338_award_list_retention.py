"""Issue #1338 review: a live award-list page keeps only its heading, year and rows.

The Smithsonian article sets each book as a heading and follows it with review
prose and a shop box. A live run validates the whole page, then reduces it to
what the award contract reads, the same page the replay fixture holds, before
it writes the live capture or the Codex capture and before it builds the model
input. The prose and the shop box never reach a file or the model.

A declared visible marker outside the rows is kept as its own text only, and
the reduced page must pass the page validation the stored capture meets later,
or it is refused by name before anything is written (review round 2).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import autoscout.award_list as award_list
import autoscout.source_collection as source_collection
import autoscout.source_collectors as collectors
from autoscout.award_list import award_rows
from autoscout.ranking_freshness import RankingFreshnessLedger
from autoscout.source_collection import SourceCollection
from autoscout.source_collection import codex_capture_filename
from autoscout.source_collection import prepare_codex_extraction_worklist
from autoscout.source_collectors.agent_model_input import model_bounded_page_data
from autoscout.source_collectors.base import validate_extraction_page_identity

ROOT = Path(__file__).resolve().parents[1]
NAME = "Smithsonian Ten Best Science Books 2026"
RUN_DATE = "2026-12-06"
PROSE = "PROSE-MARKER Take a breath and imagine what a plant might make of the molecules you breathe out."
SHOP = (
    '<div class="binding-box"><div class="amazon-associated-product"><div class="column">'
    '<h3 class="headline"><a href="https://www.amazon.com/dp/1250335167?tag=x">SHOP-MARKER Title</a></h3>'
    '<p class="associated-caption">CAPTION-MARKER From plant biologist Beronda L. Montgomery.</p>'
    "</div></div></div>"
)
MARKERS = ("PROSE-MARKER", "SHOP-MARKER", "CAPTION-MARKER", "amazon.com")
SITE_MARKER = "Smithsonian Magazine"
FOOTER = f'<footer class="site-footer"><p>FOOTER-PROSE-MARKER Subscribe today to {SITE_MARKER} for more.</p></footer>'


def _portfolio_source() -> dict[str, Any]:
    portfolio = json.loads((ROOT / "configs" / "current-weekly-portfolio.json").read_text(encoding="utf-8"))
    (source,) = [source for source in portfolio["sources"] if source["name"] == NAME]
    return {key: value for key, value in source.items() if not key.startswith("helper_metadata")}


def _fixture() -> dict[str, Any]:
    path = ROOT / "data" / "current-weekly-pilot" / "codex-capture-smithsonian-best-science-2026-200b91a3.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _live_page() -> dict[str, Any]:
    """The replay page with the article's prose and a shop box after the first heading, as a live page has them."""
    fixture = _fixture()
    html = fixture["html"]
    first_row_end = html.index("</h2>") + len("</h2>")
    html = f"{html[:first_row_end]}<p>{PROSE}</p>{SHOP}{html[first_row_end:]}"
    html = html.replace("</body>", f"{FOOTER}</body>")
    return {
        "source_page": fixture["source_page"],
        "resolved_url": fixture["resolved_url"],
        "reference_date": RUN_DATE,  # as the live fetch sets it
        "html": html,
    }


def _rows(html: str) -> list[tuple[str, str]]:
    return [(row.title, row.author) for row in award_rows(html, _portfolio_source())]


def _mentions(source: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "title": title,
            "primary_authors": [author],
            "source_url": source["url"],
            "evidence_url": source["url"],
            "signal_type": source["signal_family"],
            "signal_strength": source["expected_signal_strength"],
            "candidate_category": "adult nonfiction",
            "evidence_note": "Bounded award row on the captured source page.",
            "english_title": title,
            "search_translation": "Книга",
            "author_transliteration_note": "Автор",
        }
        for title, author in _rows(_fixture()["html"])
    ]


def test_the_injected_page_still_reads_ten_rows() -> None:
    page = _live_page()

    assert all(marker in page["html"] for marker in MARKERS)
    assert len(_rows(page["html"])) == 10


def test_a_live_agent_run_keeps_no_prose_in_its_capture_or_model_input(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = {
        **_portfolio_source(),
        "extraction_method": "agent-extraction-live",
        "enable_live": True,
        "extraction_backend": "fake",
        "capture_live_response_file": "smithsonian-page-capture.json",
    }
    source["fake_extraction_response"] = {"mentions": _mentions(source)}
    monkeypatch.setattr(collectors, "fetch_agent_source_page", lambda *_args, **_kwargs: (_live_page(), {}))
    model_pages: list[dict[str, Any]] = []
    extraction = collectors.live_agent_extraction_response

    def recording_extraction(config_path: Path, source: dict[str, Any], page_data: dict[str, Any]) -> Any:
        model_pages.append(model_bounded_page_data(page_data, 120000, source=source)[0])
        return extraction(config_path, source, page_data)

    monkeypatch.setattr(collectors, "live_agent_extraction_response", recording_extraction)
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    output_dir = tmp_path / "run"

    result = SourceCollection(config_path, output_dir, RUN_DATE, RankingFreshnessLedger()).collect([source])

    assert result.source_runs[0]["status"] == "collected", result.source_runs[0]["reason"]
    assert len(result.source_mentions) == 10
    (capture_path,) = list(output_dir.rglob("smithsonian-page-capture.json"))
    capture = capture_path.read_text(encoding="utf-8")
    (model_page,) = model_pages
    for marker in MARKERS:
        assert marker not in capture
        assert marker not in json.dumps(model_page, ensure_ascii=False)
    assert len(_rows(json.loads(capture)["html"])) == 10


def test_a_codex_capture_keeps_no_prose(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    source = {**_portfolio_source(), "extraction_method": "codex-extraction-replay"}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"run_date": RUN_DATE, "sources": [source]}), encoding="utf-8")
    monkeypatch.setattr(source_collection, "codex_source_page", lambda *_args, **_kwargs: (_live_page(), {}))

    worklist = prepare_codex_extraction_worklist(config_path, tmp_path / "run", RUN_DATE)

    assert len(worklist.work_items) == 1
    written = [path.read_text(encoding="utf-8") for path in (tmp_path / "run").rglob("*.json")]
    capture = (tmp_path / "run" / codex_capture_filename(source)).read_text(encoding="utf-8")
    for marker in MARKERS:
        assert not any(marker in text for text in written), marker
    assert len(_rows(json.loads(capture)["html"])) == 10


def _codex_source(**overrides: Any) -> dict[str, Any]:
    return {**_portfolio_source(), "extraction_method": "codex-extraction-replay", **overrides}


def _prepare_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: dict[str, Any]) -> Any:
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"run_date": RUN_DATE, "sources": [source]}), encoding="utf-8")
    monkeypatch.setattr(source_collection, "codex_source_page", lambda *_args, **_kwargs: (_live_page(), {}))
    return prepare_codex_extraction_worklist(config_path, tmp_path / "run", RUN_DATE)


def test_a_declared_marker_outside_the_rows_is_kept_as_its_own_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = _codex_source(expected_visible_markers=[SITE_MARKER])

    worklist = _prepare_codex(tmp_path, monkeypatch, source)

    assert len(worklist.work_items) == 1
    stored = json.loads((tmp_path / "run" / codex_capture_filename(source)).read_text(encoding="utf-8"))
    assert SITE_MARKER in stored["html"]
    for marker in (*MARKERS, "FOOTER-PROSE-MARKER", "Subscribe"):
        assert marker not in stored["html"], marker
    assert len(_rows(stored["html"])) == 10
    # The Codex collector validates the stored page again; it is not refused.
    validate_extraction_page_identity(
        source, stored, collector_kind="codex-extraction", freshness_reference="page_reference_date"
    )


def test_a_reduced_page_that_fails_validation_is_refused_by_name_before_it_is_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source = _codex_source(expected_visible_markers=[SITE_MARKER])
    reduce = award_list.retained_page_data

    def losing_the_marker(page_data: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
        reduced = reduce(page_data, source)
        return {**reduced, "html": reduced["html"].replace(SITE_MARKER, "")}

    monkeypatch.setattr(award_list, "retained_page_data", losing_the_marker)

    worklist = _prepare_codex(tmp_path, monkeypatch, source)

    assert worklist.work_items == []
    assert not (tmp_path / "run" / codex_capture_filename(source)).exists()
    (run,) = worklist.source_runs
    assert run["status"] == "failed"
    assert "reduced award page fails page validation" in run["reason"]
    assert "expected visible markers not found: Smithsonian Magazine" in run["reason"]


# Declared table headers outside the rows container (review round 3) -------------------------

TABLE_URL = "https://prize.example/2026/winners"


def _table_source() -> dict[str, Any]:
    return {
        "name": "Table Prize 2026",
        "url": TABLE_URL,
        "check_frequency": "annual",
        "contract_family": "award-list",
        "award_year": 2026,
        "expected_page_heading": "Table Prize 2026",
        "expected_table_headers": ["Title", "Author"],
        "award_rows_container": ".rows",
        "award_row_selector": "tr",
        "award_row_fields": {"title": "th", "author": "td"},
        "award_expected_row_count": 2,
    }


def _table_page() -> dict[str, Any]:
    html = (
        "<!doctype html><html><body><h1>Table Prize 2026</h1>"
        "<p>TABLE-PROSE-MARKER The jury met in spring.</p>"
        "<table><thead><tr><th>Title of the book</th><th>Author</th><th>Jury note</th></tr></thead>"
        '<tbody class="rows"><tr><th>Book One</th><td>Writer One</td></tr>'
        "<tr><th>Book Two</th><td>Writer Two</td></tr></tbody></table></body></html>"
    )
    return {"source_page": TABLE_URL, "resolved_url": TABLE_URL, "reference_date": RUN_DATE, "html": html}


def test_declared_table_headers_outside_the_rows_are_kept_as_one_header_row() -> None:
    from autoscout.source_collectors.base import retained_award_page

    source = _table_source()
    page = _table_page()
    validate_extraction_page_identity(source, page, collector_kind="codex-extraction", run_date=RUN_DATE)

    reduced = retained_award_page(source, page, collector_kind="codex-extraction")

    assert "TABLE-PROSE-MARKER" not in reduced["html"]
    assert "Jury note" not in reduced["html"]
    assert "<th>Title</th><th>Author</th>" in reduced["html"]
    assert [(row.title, row.author) for row in award_rows(reduced["html"], source)] == [
        ("Book One", "Writer One"),
        ("Book Two", "Writer Two"),
    ]

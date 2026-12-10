"""A ranking week given as an ISO date is stored as the source note prints it (Issue #1065).

Qualifying DeepSeek V4.1 Flash lost all 25 rows of Publishers Weekly Hardcover
Frontlist Nonfiction.  The source note prints the week as ``Sep. 19, 2026``;
the model sometimes returned ``2026-09-19``, and grounding, which compares the
week as text, refused the right week.  The week is now read from the note by
the reader the freshness check of #763 ages, and an ISO date naming the same
day is replaced with the note's own text before grounding.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from autoscout.config import load_validated_config
from autoscout.model_qualification import collected_mentions
from autoscout.ranking_freshness import RANKING_UNDATED_FRESHNESS_FIELD
from autoscout.source_collectors.agent_mentions import agent_extraction_mentions_from_response
from autoscout.source_collectors.agent_mentions import with_printed_ranking_week
from autoscout.source_week_freshness import printed_source_week
from autoscout.source_week_freshness import source_statement_week
from autoscout.source_week_freshness import source_statement_week_text

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "configs" / "current-weekly-pilot-live.json"
NAME = "Publishers Weekly Hardcover Frontlist Nonfiction"
CASE = (
    ROOT / "data" / "model-qualification" / "benchmark" / "cases" / "publishers-weekly-hardcover-frontlist-nonfiction"
)
PRINTED_WEEK = "Sep. 19, 2026"
PAGE_NOTE = "Source: Circana BookScan, for the week ended Sep. 19, 2026; appearing in the Sep. 28, 2026, print edition"
# The review's note: the week in ISO form, so the first written date is the print edition.
ISO_WEEK_NOTE = "Source: Circana BookScan, for the week ended 2026-09-19; appearing in the Sep. 28, 2026, print edition"
NOT_GROUNDED = "ranking table rank, book metadata, or source week is not grounded in one current table row"


def _source() -> dict[str, Any]:
    config = load_validated_config(CONFIG_PATH)
    return dict(next(source for source in config["sources"] if source["name"] == NAME))


def _capture(note: str = PAGE_NOTE) -> dict[str, Any]:
    with gzip.open(CASE / "capture.json.gz", "rt", encoding="utf-8") as handle:
        capture = dict(json.load(handle))
    assert PAGE_NOTE in capture["html"]
    capture["html"] = capture["html"].replace(PAGE_NOTE, note)
    return capture


def _entries(source_week: str) -> list[dict[str, Any]]:
    reference = json.loads((CASE / "reference.json").read_text(encoding="utf-8"))
    return [{**entry, "source_week": source_week} for entry in reference["entries"]]


def _collect(source_week: str, note: str = PAGE_NOTE) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    capture = _capture(note)
    return agent_extraction_mentions_from_response(
        capture, {"entries": _entries(source_week)}, _source(), str(capture["reference_date"])
    )


def test_the_capture_prints_the_week_the_freshness_check_ages() -> None:
    capture = _capture()
    text = " ".join(capture["html"].split())
    stated = source_statement_week_text(text, _source())
    assert stated is not None
    assert stated[1] == PRINTED_WEEK
    # The reader of #763 still returns the same day, so the two cannot disagree.
    assert source_statement_week(text, _source()) == stated[0]


@pytest.mark.parametrize("source_week", [PRINTED_WEEK, "week ended Sep. 19, 2026"])
def test_the_page_s_own_week_text_is_collected_as_before(source_week: str) -> None:
    mentions, dropped = _collect(source_week)
    assert dropped == []
    assert len(mentions) == 25
    assert {mention["source_week"] for mention in mentions} == {source_week}


def test_the_iso_form_of_the_same_day_is_collected_with_the_printed_week() -> None:
    mentions, dropped = _collect("2026-09-19")
    assert dropped == []
    assert len(mentions) == 25
    assert {mention["source_week"] for mention in mentions} == {PRINTED_WEEK}


@pytest.mark.parametrize(
    "source_week",
    ["2026-09-20", "2026-09-18", "2026-02-30", "2026-9-19", "20260919", "the current week"],
    ids=["day-after", "day-before", "impossible-date", "non-canonical", "basic-format", "not-a-date"],
)
def test_any_other_week_is_dropped_with_the_existing_reason(source_week: str) -> None:
    mentions, dropped = _collect(source_week)
    assert mentions == []
    assert len(dropped) == 25
    assert {row["reason"] for row in dropped} == {NOT_GROUNDED}


def test_qualification_collects_the_iso_form_as_production_does() -> None:
    capture = _capture()
    artifact = {"entries": _entries("2026-09-19")}
    mentions, drops = collected_mentions(capture, artifact, _source(), config_path=CONFIG_PATH)
    assert drops == 0
    assert len(mentions) == 25
    assert {mention["source_week"] for mention in mentions} == {PRINTED_WEEK}


def test_a_note_with_no_readable_week_leaves_the_iso_form_unchanged() -> None:
    capture = _capture()
    capture["html"] = capture["html"].replace(PRINTED_WEEK, "the latest week")
    entry = _entries("2026-09-19")[0]
    assert with_printed_ranking_week(entry, _source(), capture) == entry


def test_a_note_that_prints_its_week_in_iso_form_is_never_rewritten() -> None:
    """The first written date of such a note is the print edition, not the week (review of #1234)."""
    mentions, dropped = _collect("2026-09-28", ISO_WEEK_NOTE)
    assert mentions == []
    assert len(dropped) == 25
    assert {row["reason"] for row in dropped} == {NOT_GROUNDED}


def test_the_iso_week_such_a_note_prints_is_grounded_as_text() -> None:
    mentions, dropped = _collect("2026-09-19", ISO_WEEK_NOTE)
    assert dropped == []
    assert len(mentions) == 25
    assert {mention["source_week"] for mention in mentions} == {"2026-09-19"}


def test_only_a_note_without_an_iso_date_rewrites() -> None:
    assert printed_source_week("2026-09-28", ISO_WEEK_NOTE, {}) == "2026-09-28"
    assert printed_source_week("2026-09-19", ISO_WEEK_NOTE, {}) == "2026-09-19"
    assert printed_source_week("2026-09-19", PAGE_NOTE, {}) == PRINTED_WEEK
    # The print-edition date of a written-date note is not the week either.
    assert printed_source_week("2026-09-28", PAGE_NOTE, {}) == "2026-09-28"


def test_an_undated_ranking_is_untouched_by_the_step() -> None:
    source = {**_source(), RANKING_UNDATED_FRESHNESS_FIELD: True}
    entry = _entries("2026-09-19")[0]
    assert with_printed_ranking_week(entry, source, _capture()) == entry


def test_a_declarative_ranking_is_untouched_by_the_step() -> None:
    source = {**_source(), "ranking_row_selector": "tr"}
    entry = _entries("2026-09-19")[0]
    assert with_printed_ranking_week(entry, source, _capture()) == entry


def test_a_source_outside_the_ranking_family_is_untouched() -> None:
    source = {"name": "Some list", "url": "https://example.com/list", "family": "generic"}
    entry = _entries("2026-09-19")[0]
    assert with_printed_ranking_week(entry, source, _capture()) == entry

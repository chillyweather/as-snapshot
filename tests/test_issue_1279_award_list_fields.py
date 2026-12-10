"""Offline tests for issue #1279: an award page read by prize phrase, rows container, and row fields.

The fixture is a trimmed copy of the Shinsho Taisho 2026 page saved on
2026-11-29 (see ``tests/fixtures/issue-1279-shinsho-taisho-page.provenance.md``).
Its year and headings are images, it has no category heading, and its rows
use two markups. No test here makes a network request.
"""

from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from autoscout.award_list import REASON_DECLARATION
from autoscout.award_list import REASON_ROW_COUNT
from autoscout.award_list import REASON_ROW_SHAPE
from autoscout.award_list import REASON_ROWS_CONTAINER
from autoscout.award_list import REASON_YEAR_MISSING
from autoscout.award_list import REASON_YEAR_SUPERSEDED
from autoscout.award_list import AwardListError
from autoscout.award_list import award_page
from autoscout.award_list import mention_violation
from autoscout.award_list import page_declaration_error
from autoscout.award_list import render_replay_html
from autoscout.award_list import validate_declaration
from autoscout.capture_sanitization import sanitize_captured_html
from autoscout.cli.onboarding import COMMANDS
from autoscout.cli.onboarding import add_ranking_table_arguments
from autoscout.config import validate_config
from autoscout.replay_fixtures import build_replay_fixture_pair
from autoscout.source_collectors.contract import extraction_contract
from autoscout.source_feasibility import OUTCOME_ACCEPT
from autoscout.source_feasibility import evaluate_source_feasibility
from autoscout.source_onboarding_policy import build_metadata
from autoscout.source_page_identity import parse_visible_page_identity
from autoscout.source_probe import probe_source_candidates
from autoscout.source_scaffold import _validate_probe_evidence
from autoscout.source_scaffold import normalize_operator_metadata
from tests.door_fakes import DoorSeam

FIXTURE = Path(__file__).parent / "fixtures" / "issue-1279-shinsho-taisho-page.html"
URL = "https://www.chuko.co.jp/all-label/chuokoron/shinsho_award/"
SOURCE_NAME = "Shinsho Taisho"
REFERENCE_DATE = date(2026, 11, 29)
# The page's headings are images, so its first heading with text is the
# winner's title, set in the first row.
DETECTED_HEADING = "カウンセリングとは何か"

DECLARATION: dict[str, Any] = {
    "contract_family": "award-list",
    "award_year": 2026,
    "award_year_phrase": "新書大賞{year}",
    "award_rows_container": ".award-area",
    "award_row_selector": ".detail",
    "award_row_fields": {"title": "h4", "author": "h5, .name"},
    "award_expected_row_count": 20,
}

ROWS = (
    ("カウンセリングとは何か", "東畑開人"),
    ("ユダヤ人の歴史", "鶴見太郎"),
    ("福音派", "加藤喜之"),
    ("ケアと編集", "白石正明"),
    ("過疎ビジネス", "横山勲"),
    ("物語化批判の哲学", "難波優輝"),
    ("「あの戦争」は何だったのか", "辻田真佐憲"),
    ("日本経済の死角", "河野龍太郎"),
    ("内務省", "内務省研究会"),
    ("町の本屋はいかにしてつぶれてきたか", "飯田一史"),
    ("世界秩序が変わるとき", "齋藤ジン"),
    ("生きる言葉", "俵万智"),
    ("土と生命の46億年史", "藤井一至"),
    ("琉球処分", "塩出浩之"),
    ("日本人拉致", "蓮池薫"),
    ("歴史のなかの貨幣", "黒田明伸"),
    ("介護未満の父に起きたこと", "ジェーン・スー"),
    ("考察する若者たち", "三宅香帆"),
    ("シオニズム", "鶴見太郎"),
    ("サッチャー", "池本大輔"),
)

# Row 4 as the page prints it; the edits below change one thing in it.
ROW_4 = (
    '<div class="detail"><a href="https://www.amazon.co.jp/dp/4004320631/ref=nosim?tag=chuko2jp-22" '
    'target="_blank"><h4>ケアと編集</h4><div class="name">白石正明</div><div class="publishing">（岩波新書）'
    "</div></a></div>"
)
LEAD = "「新書大賞2026」では"


def _page() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def _edited(old: str, new: str) -> str:
    page = _page()
    assert page.count(old) == 1, old
    return page.replace(old, new)


def _source(**overrides: Any) -> dict[str, Any]:
    return {
        "name": SOURCE_NAME,
        "family": "award",
        "signal_family": "award",
        "url": URL,
        "language": "ja",
        "check_frequency": "annual",
        "refresh_cadence": "annual",
        "expected_page_heading": DETECTED_HEADING,
        "expected_signal_strength": "award winner",
        "eligible_candidate_category": "adult nonfiction",
        **DECLARATION,
        **overrides,
    }


def _refusal(html: str, **overrides: Any) -> AwardListError:
    with pytest.raises(AwardListError) as refused:
        award_page(html, _source(**overrides), reference_date=REFERENCE_DATE)
    return refused.value


def _mention(title: str, authors: list[str], **overrides: Any) -> dict[str, Any]:
    return {
        "title": title,
        "primary_authors": authors,
        "source_url": URL,
        "evidence_url": URL,
        "signal_type": "award",
        "signal_strength": "award winner",
        "candidate_category": "adult nonfiction",
        "english_title": "What Is Counselling?",
        "search_translation": "Что такое консультирование",
        "author_transliteration_note": "Тохата Кайто",
        **overrides,
    }


# --- Reading the page -------------------------------------------------------


def test_the_page_is_read_as_twenty_rows_inside_its_one_container() -> None:
    page = award_page(_page(), _source(), reference_date=REFERENCE_DATE)

    # Places 1-3 and 4-20 use different markup, and two places are tied
    # twice; the series in brackets is part of neither field.
    assert page.year == 2026
    assert page.category_headings == ()
    assert [(row.title, row.author) for row in page.rows] == list(ROWS)
    assert {(row.rank, row.identifier, row.category) for row in page.rows} == {("", "", "")}


def test_a_full_width_year_in_the_phrase_counts_as_an_occurrence() -> None:
    # The review headings print the year in full-width digits; with the lead's
    # half-width year removed they alone must still state the year.
    html = _page().replace("新書大賞2026", "新書大賞")
    assert "新書大賞２０２６" in html

    assert award_page(html, _source(), reference_date=REFERENCE_DATE).year == 2026


def test_a_year_outside_the_phrase_states_nothing() -> None:
    # The lead also says 2026年2月10日 and the logo file name says 2026; with
    # every phrase occurrence gone, the page states no award year.
    html = _page().replace("新書大賞2026", "新書大賞").replace("新書大賞２０２６", "新書大賞")

    refusal = _refusal(html)
    assert refusal.reason_code == REASON_YEAR_MISSING
    assert "never states the prize phrase" in str(refusal)


def test_a_phrase_stating_a_newer_year_is_superseded() -> None:
    html = _page().replace("新書大賞2026", "新書大賞2027").replace("新書大賞２０２６", "新書大賞２０２７")

    assert _refusal(html).reason_code == REASON_YEAR_SUPERSEDED


def test_two_occurrences_that_disagree_refuse_the_page() -> None:
    html = _edited(LEAD, "「新書大賞2025」では")

    refusal = _refusal(html)
    assert refusal.reason_code == REASON_YEAR_MISSING
    assert "different years: 2025, 2026" in str(refusal)


def test_an_older_year_in_every_occurrence_is_not_the_declared_year() -> None:
    html = _page().replace("新書大賞2026", "新書大賞2025").replace("新書大賞２０２６", "新書大賞２０２５")

    refusal = _refusal(html)
    assert refusal.reason_code == REASON_YEAR_MISSING
    assert "does not state the declared award year 2026" in str(refusal)


def test_hidden_and_script_text_is_not_an_occurrence() -> None:
    html = _edited("</body>", '<p hidden>新書大賞2027</p><script>var award = "新書大賞2027";</script></body>')

    assert award_page(html, _source(), reference_date=REFERENCE_DATE).year == 2026


def test_the_declared_year_is_still_aged_against_the_reference_date() -> None:
    with pytest.raises(AwardListError, match="award year 2026 is stale on 2028-01-05"):
        award_page(_page(), _source(), reference_date=date(2028, 1, 5))


def test_a_missing_container_refuses_the_page() -> None:
    html = _page().replace("award-area", "award-zone")

    refusal = _refusal(html)
    assert refusal.reason_code == REASON_ROWS_CONTAINER
    assert "appears 0 times" in str(refusal)


def test_a_repeated_container_refuses_the_page() -> None:
    html = _edited("</body>", '<div class="award-area"><p>Archive</p></div></body>')

    refusal = _refusal(html)
    assert refusal.reason_code == REASON_ROWS_CONTAINER
    assert "appears 2 times" in str(refusal)


def test_a_row_outside_the_container_is_not_a_row() -> None:
    html = _edited("</body>", '<div class="detail"><h4>Elsewhere</h4><h5>Someone</h5></div></body>')

    assert len(award_page(html, _source(), reference_date=REFERENCE_DATE).rows) == 20


def test_a_row_without_an_author_refuses_the_page() -> None:
    html = _edited(ROW_4, ROW_4.replace('<div class="name">白石正明</div>', ""))

    refusal = _refusal(html)
    assert refusal.reason_code == REASON_ROW_SHAPE
    assert "award row 4 has no author element" in str(refusal)


def test_a_row_with_two_titles_refuses_the_page() -> None:
    html = _edited(ROW_4, ROW_4.replace("<h4>ケアと編集</h4>", "<h4>ケアと編集</h4><h4>ケアと編集 新版</h4>"))

    refusal = _refusal(html)
    assert refusal.reason_code == REASON_ROW_SHAPE
    assert "award row 4 has 2 title elements" in str(refusal)


def test_a_row_with_a_blank_title_refuses_the_page() -> None:
    html = _edited(ROW_4, ROW_4.replace("<h4>ケアと編集</h4>", "<h4> <span></span></h4>"))

    refusal = _refusal(html)
    assert refusal.reason_code == REASON_ROW_SHAPE
    assert "award row 4 has a blank title element" in str(refusal)


def test_a_field_set_inside_the_other_field_refuses_the_page() -> None:
    html = _edited(
        ROW_4,
        ROW_4.replace(
            '<h4>ケアと編集</h4><div class="name">白石正明</div>',
            '<h4>ケアと編集<span class="name">白石正明</span></h4>',
        ),
    )

    assert "inside another" in str(_refusal(html))


def test_a_hidden_field_element_is_not_a_field() -> None:
    html = _edited(ROW_4, ROW_4.replace("<h4>ケアと編集</h4>", "<h4>ケアと編集</h4><h4 hidden>Care and Editing</h4>"))

    assert award_page(html, _source(), reference_date=REFERENCE_DATE).rows[3].title == "ケアと編集"


def test_a_changed_row_count_refuses_the_page() -> None:
    refusal = _refusal(_page(), award_expected_row_count=21)

    assert refusal.reason_code == REASON_ROW_COUNT
    assert "exposes 20 rows; expected exactly 21" in str(refusal)


def test_authors_are_split_with_the_declared_conjunction() -> None:
    html = _edited(ROW_4, ROW_4.replace("白石正明", "白石正明 and 山田花子"))
    page = award_page(html, _source(award_author_conjunction="and"), reference_date=REFERENCE_DATE)

    assert page.rows[3].author == "白石正明 and 山田花子"
    source = _source(award_author_conjunction="and")
    title = "ケアと編集"
    assert mention_violation(*[_mention(title, ["白石正明", "山田花子"])] * 2, {"html": html}, source) == ""
    assert "not grounded" in mention_violation(*[_mention(title, ["白石正明"])] * 2, {"html": html}, source)


# --- Declarations -----------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"award_year_selector": ".lead"}, "award_year_phrase must not be declared with award_year_selector"),
        ({"award_category_heading": "Top 20"}, "award_rows_container must not be declared with award_category_heading"),
        (
            {"award_additional_category_headings": ["Top 20"]},
            "award_rows_container must not be declared with award_additional_category_headings",
        ),
        (
            {"award_category_label_element": "strong"},
            "award_rows_container must not be declared with award_category_label_element",
        ),
        ({"award_row_format": "{title} {author}"}, "award_row_fields must not be declared with award_row_format"),
        ({"award_row_split_first": True}, "award_row_fields must not be declared with award_row_split_first"),
        ({"award_row_title_element": "em"}, "award_row_fields must not be declared with award_row_title_element"),
        ({"award_year_phrase": "新書大賞"}, "must contain {year} exactly once"),
        ({"award_year_phrase": "{year}{year}"}, "must contain {year} exactly once"),
        ({"award_year_phrase": "（{year}）"}, "must name the prize around {year}"),
        ({"award_year_phrase": "Prize {year} {edition}"}, "contains a brace outside {year}"),
        ({"award_rows_container": "div"}, "award_rows_container must be .class tokens"),
        ({"award_row_fields": {"title": "h4"}}, "exactly the keys title and author"),
        ({"award_row_fields": {"title": "h4", "author": ""}}, "author must be a nonblank selector"),
        ({"award_row_fields": {"title": "h4, h3", "author": "h5"}}, "title must be an element name"),
        ({"award_row_fields": {"title": "img", "author": "h5"}}, "title must be an element name"),
        ({"award_row_fields": {"title": "h4", "author": "h5, h4"}}, "must name different elements"),
        ({"award_row_fields": "h4, h5"}, "exactly the keys title and author"),
        ({"award_rows_container": "", "award_row_fields": {}}, "requires award_category_heading, award_row_format"),
    ],
)
def test_an_unusable_declaration_is_refused_by_the_page_check_the_validator_and_the_scaffold(
    overrides: dict[str, Any], fragment: str
) -> None:
    source = _source(**overrides)

    assert fragment in page_declaration_error(source)
    assert fragment in validate_declaration(source)
    with pytest.raises(AwardListError) as refused:
        award_page(_page(), source, reference_date=REFERENCE_DATE)
    assert refused.value.reason_code == REASON_DECLARATION


def test_the_declaration_is_valid_and_the_configuration_loads_it() -> None:
    assert validate_declaration(_source()) == ""
    errors = validate_config({"sources": [_source()]})
    assert not [error for error in errors if "award" in error], errors
    bad = validate_config({"sources": [_source(award_row_format="{title} {author}")]})
    assert any("award_row_fields must not be declared with award_row_format" in error for error in bad)


def test_the_scaffold_keeps_the_three_declarations() -> None:
    operator = {
        "source_name": SOURCE_NAME,
        "access_status": "open",
        "country": "Japan",
        "market": "Japan",
        "expected_category": "adult nonfiction",
        "url_stability": "stable",
        "extraction_notes": "Metadata only.",
        "lifecycle_note": "Issue #1279 active and reversible during probation.",
        "notes": "Issue #1279.",
    }
    metadata = normalize_operator_metadata({**_source(), **operator})

    assert {field: metadata[field] for field in DECLARATION} == DECLARATION


def test_the_probe_scaffold_and_add_source_cli_accept_the_three_declarations() -> None:
    parser = argparse.ArgumentParser()
    COMMANDS["probe-source-candidate"].register(parser.add_subparsers(dest="command"))
    probe = parser.parse_args(
        [
            "probe-source-candidate",
            "--url",
            URL,
            "--award-year-phrase",
            "新書大賞{year}",
            "--award-rows-container",
            ".award-area",
            "--award-row-fields",
            json.dumps(DECLARATION["award_row_fields"]),
        ]
    )
    assert probe.award_year_phrases == ["新書大賞{year}"]
    assert probe.award_rows_containers == [".award-area"]
    assert probe.award_row_fields == [DECLARATION["award_row_fields"]]
    with pytest.raises(SystemExit):
        parser.parse_args(["probe-source-candidate", "--url", URL, "--award-row-fields", "h4"])
    # scaffold-source and add-source declare the same fields through one helper.
    scaffold = argparse.ArgumentParser()
    add_ranking_table_arguments(scaffold)
    declared = scaffold.parse_args(
        [
            "--award-year-phrase",
            "新書大賞{year}",
            "--award-rows-container",
            ".award-area",
            "--award-row-fields",
            json.dumps(DECLARATION["award_row_fields"]),
        ]
    )
    assert (declared.award_year_phrase, declared.award_rows_container, declared.award_row_fields) == (
        "新書大賞{year}",
        ".award-area",
        DECLARATION["award_row_fields"],
    )


# --- Grounding --------------------------------------------------------------


def test_a_mention_grounds_in_one_row_by_exact_title_and_complete_authors() -> None:
    page = {"html": _page()}
    source = _source()

    assert mention_violation(*[_mention("カウンセリングとは何か", ["東畑開人"])] * 2, page, source) == ""
    assert mention_violation(*[_mention("シオニズム", ["鶴見太郎"])] * 2, page, source) == ""
    # The series is not part of the title, and a wrong author is not grounded.
    assert "not grounded" in mention_violation(*[_mention("ケアと編集（岩波新書）", ["白石正明"])] * 2, page, source)
    assert "not grounded" in mention_violation(*[_mention("シオニズム", ["加藤喜之"])] * 2, page, source)


@pytest.mark.parametrize(("field", "value"), [("current_rank", 1), ("isbn", "9784065411955")])
def test_a_supplied_rank_or_identifier_is_refused_on_unranked_rows(field: str, value: Any) -> None:
    mention = _mention("カウンセリングとは何か", ["東畑開人"], **{field: value})

    assert "is not the" in mention_violation(mention, mention, {"html": _page()}, _source())


def test_the_extraction_contract_names_the_container_and_the_fields() -> None:
    rules = " ".join(extraction_contract(_source())["rules"])

    assert "inside the page's '.award-area' element for the 2026 award" in rules
    assert "title in its 'h4' element and its authors in its 'h5, .name' element" in rules
    assert "The rows are unranked. Do not return current_rank." in rules
    assert "listed under" not in rules
    assert "Each row is written as" not in rules


# --- Replay and probe -------------------------------------------------------

_HELPER: dict[str, Any] = {
    "version": 1,
    "source_url": URL,
    "language": "ja",
    "entries": [
        {
            "title": title,
            "author": author,
            "evidence_url": URL,
            "english_title": f"Shinsho Taisho 2026 book {index}",
            "search_translation": f"Книга {index} премии Синсё Тайсё",
            "author_transliteration_note": f"Автор книги {index}",
        }
        # The replay pair carries the probe's representative rows, the first three.
        for index, (title, author) in enumerate(ROWS[:3], start=1)
    ],
}


def _evidence(html: str) -> dict[str, Any]:
    return {
        "collection_mode": "source-candidate-probe",
        "source_url": URL,
        "source_page": URL,
        "resolved_url": URL,
        "head_status": 200,
        "get_status": 200,
        "reference_date": REFERENCE_DATE.isoformat(),
        "html": html,
        "source_name": SOURCE_NAME,
        "signal_family": "award",
        "contract_family": "award-list",
        "contract_metadata": dict(DECLARATION),
    }


def test_the_replay_page_keeps_the_phrase_the_container_and_the_fields_and_nothing_else() -> None:
    replay = render_replay_html(_page(), _source(), DETECTED_HEADING)

    assert "新書大賞2026" in replay
    assert replay.count("award-area") == 1
    for prose in ("レビュー", "インタビュー", "講談社現代新書", "とうはた", "有識者"):
        assert prose not in replay
    original = award_page(_page(), _source(), reference_date=REFERENCE_DATE)
    replayed = award_page(replay, _source(), reference_date=REFERENCE_DATE)
    assert replayed.year == original.year
    assert [(row.title, row.author) for row in replayed.rows] == [(row.title, row.author) for row in original.rows]


def _synthetic(rows: str, *, before: str = "<p>Prize 2026</p>") -> str:
    return f"<!doctype html><html><body><h1>Book Prize</h1>{before}{rows}<footer>Archive</footer></body></html>"


def _synthetic_source(**overrides: Any) -> dict[str, Any]:
    return _source(**{"award_year_phrase": "Prize {year}", "award_expected_row_count": 2, **overrides})


# Each accepted declaration shape, its page, and the rows it reads.
_TWO_ROWS = [("Book One", "Writer One"), ("Book Two", "Writer Two")]
_ALL_INLINE_TAGS = "span, b, i, em, small, u, mark, cite, q, sub, sup, abbr"
_SHAPES: dict[str, tuple[str, dict[str, Any], list[tuple[str, str]]]] = {
    "shinsho fixture": ("", {}, list(ROWS)),
    "page title inside the container": (
        _synthetic(
            '<div class="list"><h2 class="ttl">Book Prize</h2>'
            '<div class="row"><h4>Book One</h4><h5>Writer One</h5></div>'
            '<div class="row"><h4>Book Two</h4><h5>Writer Two</h5></div></div>'
        ),
        {
            "visible_title_selector": ".list > .ttl",
            "award_rows_container": ".list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": "h4", "author": "h5"},
        },
        _TWO_ROWS,
    ),
    "second author alternative matched": (
        _synthetic(
            '<div class="list"><div class="row"><div class="meta">Book One</div><h5>Writer One</h5></div>'
            '<div class="row"><div class="meta">Book Two</div><h5>Writer Two</h5></div></div>'
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": ".meta", "author": ".meta > .by, h5"},
        },
        _TWO_ROWS,
    ),
    "table rows with header title cells": (
        _synthetic(
            '<table class="list"><tr><th>Book One</th><td>Writer One</td></tr>'
            "<tr><th>Book Two</th><td>Writer Two</td></tr></table>"
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": "tr",
            "award_row_fields": {"title": "th", "author": "td"},
        },
        _TWO_ROWS,
    ),
    "every inline tag declared": (
        _synthetic(
            '<div class="list"><div class="row"><p class="t">Book One</p><b>Writer One</b></div>'
            '<div class="row"><p class="t">Book Two</p><abbr>Writer Two</abbr></div></div>'
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": ".t", "author": _ALL_INLINE_TAGS},
        },
        _TWO_ROWS,
    ),
    "table rows under a category heading": (
        _synthetic(
            "<h2>Winners</h2><table><tr><th>Book One</th><td>Writer One</td></tr>"
            "<tr><th>Book Two</th><td>Writer Two</td></tr></table>"
        ),
        {
            "award_rows_container": "",
            "award_category_heading": "Winners",
            "award_row_selector": "tr",
            "award_row_fields": {"title": "th", "author": "td"},
        },
        _TWO_ROWS,
    ),
    "page title that is also the year label": (
        _synthetic(
            '<div class="list"><h2 class="ttl">Prize 2026</h2>'
            '<div class="row"><h4>Book One</h4><h5>Writer One</h5></div>'
            '<div class="row"><h4>Book Two</h4><h5>Writer Two</h5></div></div>',
            before="",
        ),
        {
            "visible_title_selector": ".list > .ttl",
            "award_year_phrase": "",
            "award_year_selector": ".list > .ttl",
            "award_rows_container": ".list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": "h4", "author": "h5"},
        },
        _TWO_ROWS,
    ),
    "container chain through a classed body": (
        '<!doctype html><html class="js"><body class="page"><h1>Book Prize</h1><p>Prize 2026</p>'
        '<div class="list"><div class="row"><h4>Book One</h4><h5>Writer One</h5></div>'
        '<div class="row"><h4>Book Two</h4><h5>Writer Two</h5></div></div></body></html>',
        {
            "award_rows_container": ".page > .list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": "h4", "author": "h5"},
        },
        _TWO_ROWS,
    ),
    "container on the body": (
        '<!doctype html><html><body class="page"><h1>Book Prize</h1><p>Prize 2026</p>'
        '<div class="row"><h4>Book One</h4><h5>Writer One</h5></div>'
        '<div class="row"><h4>Book Two</h4><h5>Writer Two</h5></div></body></html>',
        {
            "award_rows_container": ".page",
            "award_row_selector": ".row",
            "award_row_fields": {"title": "h4", "author": "h5"},
        },
        _TWO_ROWS,
    ),
    "field chain inside the row": (
        _synthetic(
            '<div class="list"><div class="row"><div class="meta"><span class="book">Book One</span></div>'
            "<i>Writer One</i></div>"
            '<div class="row"><div class="meta"><span class="book">Book Two</span></div><i>Writer Two</i></div></div>'
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": ".meta > .book", "author": "i"},
        },
        _TWO_ROWS,
    ),
    "field text across phrasing markup and furigana": (
        _synthetic(
            '<div class="list"><div class="row"><h4>Learn C<code>++</code> Today</h4><h5>Writer One</h5></div>'
            '<div class="row"><h4><ruby>漢<rp>(</rp><rt>かん</rt><rp>)</rp>字<rt>じ</rt></ruby>の本</h4>'
            "<h5><ruby>東畑<rt>とうはた</rt></ruby>開人</h5></div></div>"
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": "h4", "author": "h5"},
        },
        [("Learn C++ Today", "Writer One"), ("漢字の本", "東畑開人")],
    ),
    "class rows under a category heading": (
        _synthetic(
            '<h2>Winners</h2><div class="list"><div class="row"><span>Book One</span><i class="by">Writer One</i>'
            '</div><div class="row"><span>Book Two</span><i class="by">Writer Two</i></div></div>'
        ),
        {
            "award_rows_container": "",
            "award_category_heading": "Winners",
            "award_row_selector": ".list > .row",
            "award_row_fields": {"title": "span", "author": ".by"},
        },
        _TWO_ROWS,
    ),
    "container is the row parent": (
        _synthetic(
            '<div class="list"><div class="row"><h4>Book One</h4><h5>Writer One</h5></div>'
            '<div class="row"><h4>Book Two</h4><h5>Writer Two</h5></div></div>'
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": ".list > .row",
            "award_row_fields": {"title": "h4", "author": "h5"},
        },
        [("Book One", "Writer One"), ("Book Two", "Writer Two")],
    ),
    "class field beside a span title": (
        _synthetic(
            '<div class="list"><div class="row"><span>Book One</span><div class="name">Writer One</div></div>'
            '<div class="row"><span>Book Two</span><div class="name">Writer Two</div></div></div>'
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": "span", "author": ".name"},
        },
        [("Book One", "Writer One"), ("Book Two", "Writer Two")],
    ),
    "heading rows": (
        _synthetic(
            '<div class="list"><h4 class="row"><span class="t">Book One</span> <span class="a">Writer One</span></h4>'
            '<h4 class="row"><span class="t">Book Two</span> <span class="a">Writer Two</span></h4></div>'
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": ".row",
            "award_row_fields": {"title": ".t", "author": ".a"},
        },
        [("Book One", "Writer One"), ("Book Two", "Writer Two")],
    ),
    "class chain author beside a b title": (
        _synthetic(
            '<ul class="list"><li><b>Book One</b><p class="by">by <span class="name">Writer One</span></p></li>'
            '<li><b>Book Two</b><p class="by">by <span class="name">Writer Two</span></p></li></ul>'
        ),
        {
            "award_rows_container": ".list",
            "award_row_selector": "li",
            "award_row_fields": {"title": "b", "author": ".by > .name"},
        },
        [("Book One", "Writer One"), ("Book Two", "Writer Two")],
    ),
}


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_every_accepted_declaration_replays_to_the_same_rows(shape: str) -> None:
    html, overrides, rows = _SHAPES[shape]
    source = _source() if not html else _synthetic_source(**overrides)
    html = html or _page()
    original = award_page(html, source, reference_date=REFERENCE_DATE)
    assert [(row.title, row.author) for row in original.rows] == rows
    # The probe takes the page heading the way the replay page is checked.
    title_selector = str(source.get("visible_title_selector") or "")
    heading = parse_visible_page_identity(html, title_selector).identity_texts[0]

    # Replay fixtures store the page sanitized, so the round trip does too.
    replay = sanitize_captured_html(render_replay_html(html, source, heading))
    replayed = award_page(replay, source, reference_date=REFERENCE_DATE)

    assert replayed.year == original.year == 2026
    assert [(row.title, row.author) for row in replayed.rows] == rows
    assert parse_visible_page_identity(replay, title_selector).identity_texts[0] == heading


def test_the_replay_states_a_page_title_that_is_also_the_year_label_once() -> None:
    html, overrides, _rows = _SHAPES["page title that is also the year label"]
    replay = render_replay_html(html, _synthetic_source(**overrides), "Prize 2026")

    assert replay.count("Prize 2026") == 1


def test_the_replay_keeps_the_classes_the_page_set_on_html_and_body() -> None:
    html, overrides, _rows = _SHAPES["container chain through a classed body"]
    replay = render_replay_html(html, _synthetic_source(**overrides), "Book Prize")

    assert '<html class="js"><body class="page">' in replay
    assert replay.count("<body") == 1


@pytest.mark.parametrize("title", [".edition > .row > .book", ".row > .book"])
@pytest.mark.parametrize("bounded_by", ["container", "heading"])
def test_a_field_selector_that_needs_the_row_or_its_ancestors_does_not_match(title: str, bounded_by: str) -> None:
    rows = (
        '<div class="row"><span class="book">Book One</span><i>Writer One</i></div>'
        '<div class="row"><span class="book">Book Two</span><i>Writer Two</i></div>'
    )
    declarations: dict[str, Any] = {
        "award_row_selector": ".row",
        "award_row_fields": {"title": title, "author": "i"},
    }
    if bounded_by == "container":
        html = _synthetic(f'<div class="edition list">{rows}</div>')
        declarations["award_rows_container"] = ".list"
    else:
        html = _synthetic(f'<h2>Winners</h2><div class="edition">{rows}</div>')
        declarations.update({"award_rows_container": "", "award_category_heading": "Winners"})
    source = _synthetic_source(**declarations)

    # A field is read from the row alone, live and in replay alike.
    with pytest.raises(AwardListError) as refused:
        award_page(html, source, reference_date=REFERENCE_DATE)
    assert "award row 1 has no title element" in str(refused.value)
    relative = _synthetic_source(**{**declarations, "award_row_fields": {"title": ".book", "author": "i"}})
    replay = render_replay_html(html, relative, "Book Prize")
    assert len(award_page(replay, relative, reference_date=REFERENCE_DATE).rows) == 2


def test_the_replay_renders_a_page_title_inside_the_container_in_that_one_container() -> None:
    html, overrides, _rows = _SHAPES["page title inside the container"]
    replay = render_replay_html(html, _synthetic_source(**overrides), "Book Prize")

    assert replay.count('class="list"') == 1
    assert parse_visible_page_identity(replay, ".list > .ttl").identity_texts == ("Book Prize",)


def test_the_replay_keeps_table_cells_direct_children_of_their_row() -> None:
    html, overrides, _rows = _SHAPES["table rows with header title cells"]
    replay = render_replay_html(html, _synthetic_source(**overrides), "Book Prize")

    assert "<tr><th>Book One</th><td>Writer One</td></tr>" in replay


def test_the_replay_renders_the_author_alternative_the_row_matched() -> None:
    html, overrides, _rows = _SHAPES["second author alternative matched"]
    replay = render_replay_html(html, _synthetic_source(**overrides), "Book Prize")

    assert "<h5>Writer One</h5>" in replay
    assert 'class="by"' not in replay


def test_the_replay_renders_a_container_that_is_the_row_parent_once() -> None:
    html, overrides, _rows = _SHAPES["container is the row parent"]

    assert render_replay_html(html, _synthetic_source(**overrides), "Book Prize").count('class="list"') == 1


def test_a_row_that_is_itself_a_heading_is_a_row_inside_the_container() -> None:
    html, overrides, _rows = _SHAPES["heading rows"]

    assert len(award_page(html, _synthetic_source(**overrides), reference_date=REFERENCE_DATE).rows) == 2


@pytest.mark.parametrize(
    ("statement", "states_the_year"),
    [("2026 Prize", True), ("12026 Prize", False), ("Prize 20261", False), ("Prize 2026", True)],
)
def test_a_year_at_either_end_of_the_phrase_must_not_run_into_other_digits(
    statement: str, states_the_year: bool
) -> None:
    phrase = "{year} Prize" if statement.endswith("Prize") else "Prize {year}"
    html, overrides, _rows = _SHAPES["container is the row parent"]
    html = html.replace("<p>Prize 2026</p>", f"<p>{statement}</p>")
    source = _synthetic_source(**{**overrides, "award_year_phrase": phrase})

    if states_the_year:
        assert award_page(html, source, reference_date=REFERENCE_DATE).year == 2026
    else:
        with pytest.raises(AwardListError) as refused:
            award_page(html, source, reference_date=REFERENCE_DATE)
        assert refused.value.reason_code == REASON_YEAR_MISSING


SPACED_FIELDS = {"title": " h4 ", "author": "h5,.name"}
CANONICAL_FIELDS = {"title": "h4", "author": "h5, .name"}


def test_the_probe_retains_the_row_fields_in_the_spelling_the_scaffold_compares(
    door_seam: DoorSeam, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("autoscout.source_probe.date", _ProbeDate)
    declaration = {key: value for key, value in DECLARATION.items() if key != "contract_family"}
    door_seam.opener(lambda _request, **_kwargs: _response(_page()))
    code = probe_source_candidates(
        [URL],
        [SOURCE_NAME],
        ["award"],
        contract_families=["award-list"],
        contract_metadata=[{**declaration, "award_row_fields": SPACED_FIELDS}],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report
    assert report["candidates"][0]["contract_metadata"]["award_row_fields"] == CANONICAL_FIELDS
    capture = json.loads(next((tmp_path / "captures").glob("*.json")).read_text(encoding="utf-8"))
    assert capture["contract_metadata"]["award_row_fields"] == CANONICAL_FIELDS


@pytest.mark.parametrize("retained", [SPACED_FIELDS, CANONICAL_FIELDS])
@pytest.mark.parametrize("declared", [SPACED_FIELDS, CANONICAL_FIELDS])
def test_the_scaffold_reads_one_row_fields_declaration_in_either_spelling(
    retained: dict[str, str], declared: dict[str, str]
) -> None:
    operator = normalize_operator_metadata(
        {
            **_source(award_row_fields=declared),
            "source_name": SOURCE_NAME,
            "access_status": "open",
            "country": "Japan",
            "market": "Japan",
            "expected_category": "adult nonfiction",
            "url_stability": "stable",
            "extraction_notes": "Metadata only.",
            "lifecycle_note": "Issue #1279 active and reversible during probation.",
            "notes": "Issue #1279.",
        }
    )
    assert operator["award_row_fields"] == CANONICAL_FIELDS
    evidence = _evidence(_page())
    evidence["contract_metadata"] = {**DECLARATION, "award_row_fields": retained}

    _validate_probe_evidence(evidence, operator)


def _phrase_page(statement: str, *, head: str = "") -> str:
    html, _overrides, _rows = _SHAPES["container is the row parent"]
    html = html.replace("<p>Prize 2026</p>", statement)
    return html.replace("<!doctype html><html>", f"<!doctype html><html><head>{head}</head>") if head else html


def _phrase_source(phrase: str = "Prize {year}") -> dict[str, Any]:
    _html, overrides, _rows = _SHAPES["container is the row parent"]
    return _synthetic_source(**{**overrides, "award_year_phrase": phrase})


def _phrase_year(html: str, phrase: str = "Prize {year}") -> int | str:
    try:
        return award_page(html, _phrase_source(phrase), reference_date=REFERENCE_DATE).year
    except AwardListError as exc:
        return exc.reason_code


@pytest.mark.parametrize(
    ("head", "body", "expected"),
    [
        ("<title>Prize 2027</title>", "<p>Prize 2026</p>", 2026),
        ("<title>Prize 2026</title>", "<p>Book Prize</p>", REASON_YEAR_MISSING),
        ('<meta name="description" content="Prize 2027"><title>Prize 2025</title>', "<p>Prize 2026</p>", 2026),
    ],
)
def test_the_browser_title_and_document_metadata_state_no_award_year(head: str, body: str, expected: int | str) -> None:
    assert _phrase_year(_phrase_page(body, head=head)) == expected


@pytest.mark.parametrize(
    ("phrase", "body", "expected"),
    [
        ("National Book Award {year}", "<p>International Book Award 2026</p>", REASON_YEAR_MISSING),
        ("National Book Award {year}", "<p>The National Book Award 2026 goes to</p>", 2026),
        ("{year} Book Award", "<p>2026 Book Awards</p>", REASON_YEAR_MISSING),
        ("{year} Book Award", "<p>The 2026 Book Award.</p>", 2026),
        ("Премия {year}", "<p>Супер-Премия 2026</p>", 2026),
        ("Премия {year}", "<p>Суперпремия 2026</p>", REASON_YEAR_MISSING),
        ("新書大賞{year}", "<p>「新書大賞2026」では</p>", 2026),
        ("新書大賞{year}", "<p>第19回新書大賞2026</p>", 2026),
    ],
)
def test_a_prize_name_in_a_spaced_script_does_not_match_inside_another_word(
    phrase: str, body: str, expected: int | str
) -> None:
    assert _phrase_year(_phrase_page(body), phrase) == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<p>新書大賞<time>2026</time></p>", 2026),
        ("<p>新書大賞<data value='2026'>2026</data></p>", 2026),
        ("<p><span>新書</span>大賞<s></s>2026</p>", 2026),
        ("<p>新書大賞<wbr>2026</p>", 2026),
        ("<p>新書大賞<br>2026</p>", REASON_YEAR_MISSING),
        ("<p>新書大賞</p><p>2026</p>", REASON_YEAR_MISSING),
    ],
)
def test_inline_markup_does_not_split_the_phrase_and_a_line_break_does(body: str, expected: int | str) -> None:
    assert _phrase_year(_phrase_page(body), "新書大賞{year}") == expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("<p>Prize <time>2026</time></p>", 2026),
        ("<p>Prize\n   2026</p>", 2026),
        ("<p>Prize<br>2026</p>", REASON_YEAR_MISSING),
        ("<p>Prize <br> 2026</p>", REASON_YEAR_MISSING),
        ("<p>Prize</p><p>2026</p>", REASON_YEAR_MISSING),
        ("<div>Prize <div>2026</div></div>", REASON_YEAR_MISSING),
    ],
)
def test_a_spaced_phrase_is_matched_within_one_run_of_text(body: str, expected: int | str) -> None:
    assert _phrase_year(_phrase_page(body)) == expected


def test_a_row_that_holds_another_row_refuses_the_page() -> None:
    html = _synthetic(
        '<div class="list"><div class="row"><h4>Book One</h4><div class="row"><h5>Writer One</h5></div></div>'
        '<div class="row"><h4>Book Two</h4><h5>Writer Two</h5></div></div>'
    )
    source = _synthetic_source(
        award_rows_container=".list",
        award_row_selector=".row",
        award_row_fields={"title": "h4", "author": "h5"},
    )

    with pytest.raises(AwardListError) as refused:
        award_page(html, source, reference_date=REFERENCE_DATE)
    assert refused.value.reason_code == REASON_ROW_SHAPE
    assert "award row 1 holds another row" in str(refused.value)


@pytest.mark.parametrize("declared", [SPACED_FIELDS, CANONICAL_FIELDS])
@pytest.mark.parametrize("retained", [SPACED_FIELDS, CANONICAL_FIELDS])
def test_add_source_reads_one_row_fields_declaration_in_either_spelling(
    retained: dict[str, str], declared: dict[str, str]
) -> None:
    evidence = _evidence(_page())
    evidence["contract_metadata"] = {**DECLARATION, "award_row_fields": retained}
    verdict = evaluate_source_feasibility(_source(), evidence)
    assert verdict.outcome == OUTCOME_ACCEPT, verdict.reason
    options = {
        **_source(award_row_fields=declared),
        # An annual source declares its edition before add-source previews it (Issue #1293).
        "annual_edition": {
            "edition_year": 2026,
            "landing_url": URL,
            "release_window": {"opens": "02-01", "closes": "03-31"},
            "stages": ["list"],
            "tracked_stage": "list",
        },
        "source_name": SOURCE_NAME,
        "access_status": "open",
        "country": "Japan",
        "market": "Japan",
        "expected_category": "adult nonfiction",
        "url_stability": "stable",
        "extraction_notes": "Metadata only.",
        "lifecycle_note": "Issue #1279 active and reversible during probation.",
        "notes": "Issue #1279.",
    }

    assert build_metadata(options, evidence, verdict)["award_row_fields"] == CANONICAL_FIELDS


def test_the_replay_pair_is_mutually_grounded() -> None:
    pair = build_replay_fixture_pair(
        URL,
        "shinsho-taisho",
        _evidence(_page()),
        signal_strength="award winner",
        candidate_category="adult nonfiction",
        language="ja",
        helper_metadata=_HELPER,
    )

    assert pair.entry_count == 3
    mentions = pair.extraction["mentions"]
    assert [(mention["title"], mention["primary_authors"]) for mention in mentions] == [
        (title, [author]) for title, author in ROWS[:3]
    ]
    # The retained page is the whole list, and reads back as it.
    assert len(award_page(pair.page["html"], _source(), reference_date=REFERENCE_DATE).rows) == 20
    for mention in mentions:
        assert not {"current_rank", "isbn", "source_week"} & mention.keys()


class _ProbeDate(date):
    @classmethod
    def today(cls) -> _ProbeDate:
        return cls(2026, 11, 29)


def _response(html: str) -> Any:
    class Response:
        status = 200

        def read(self, _limit: int) -> bytes:
            return html.encode()

        def geturl(self) -> str:
            return URL

        def close(self) -> None:
            return None

    return Response()


def test_the_probe_accepts_the_page_with_the_three_declarations(
    door_seam: DoorSeam, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("autoscout.source_probe.date", _ProbeDate)
    declaration = {key: value for key, value in DECLARATION.items() if key != "contract_family"}
    door_seam.opener(lambda _request, **_kwargs: _response(_page()))
    code = probe_source_candidates(
        [URL],
        [SOURCE_NAME],
        ["award"],
        contract_families=["award-list"],
        contract_metadata=[declaration],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 0, report
    candidate = report["candidates"][0]
    assert candidate["outcome"] == OUTCOME_ACCEPT, candidate
    assert candidate["bounded_entry_count"] == 20
    assert candidate["detected_heading"] == DETECTED_HEADING
    assert candidate["contract_metadata"]["award_row_fields"] == DECLARATION["award_row_fields"]
    capture = json.loads(next((tmp_path / "captures").glob("*.json")).read_text(encoding="utf-8"))
    pair = build_replay_fixture_pair(
        URL,
        "shinsho-taisho",
        capture,
        signal_strength="award winner",
        candidate_category="adult nonfiction",
        language="ja",
        helper_metadata=_HELPER,
    )
    assert pair.entry_count == 3


def test_the_probe_refuses_an_illegal_combination_before_network(
    door_seam: DoorSeam, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    declaration = {**DECLARATION, "award_category_heading": "Top 20"}
    door_seam.opener(lambda *_args, **_kwargs: pytest.fail("network must not be called"))
    code = probe_source_candidates(
        [URL],
        contract_families=["award-list"],
        contract_metadata=[declaration],
        ledger_path=tmp_path / "ledger.json",
    )
    report = json.loads(capsys.readouterr().out)
    assert code == 2
    assert "award_rows_container must not be declared with award_category_heading" in report["error"]

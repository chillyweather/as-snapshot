"""Issue #1277, ADR 0025: declared contributor roles, role exclusion and title suffixes of ranking rows.

Synthetic pages only: a detail-route list in the Yes24 shape and a source-page
list in the Kinokuniya shape. No test here makes a network request.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import autoscout.source_collectors as collectors
from autoscout import source_page_identity
from autoscout.cli import onboarding
from autoscout.codex_recovery import CodexCliExtractionAgent
from autoscout.codex_recovery import ExtractionAttempt
from autoscout.codex_recovery import ExtractionStatus
from autoscout.config import validate_config
from autoscout.extraction_completeness import capture_listing_row_count
from autoscout.isbn_author_verification import evidence_from_response
from autoscout.observed_extraction import validate_extraction_artifact
from autoscout.ranking_contributors import RANKING_CONTRIBUTOR_FIELDS
from autoscout.ranking_contributors import RANKING_MODEL_INPUT_CLASSES
from autoscout.ranking_contributors import RankingContributorDeclaration
from autoscout.ranking_freshness import RankingFreshnessLedger
from autoscout.ranking_freshness import ranking_row_fingerprint
from autoscout.replay_fixtures import build_replay_fixture_pair
from autoscout.source_collection import SourceCollection
from autoscout.source_collection import prepare_codex_extraction_worklist
from autoscout.source_collectors import agent_backends
from autoscout.source_collectors import fetch_agent_source_page
from autoscout.source_collectors.agent_model_input import clean_ranking_capture
from autoscout.source_collectors.agent_model_input import clean_ranking_page_data
from autoscout.source_collectors.agent_model_input import model_bounded_page_data
from autoscout.source_collectors.contract import agent_extraction_prompt
from autoscout.source_collectors.contract import extraction_contract
from autoscout.source_feasibility import OUTCOME_ACCEPT
from autoscout.source_feasibility import OUTCOME_REJECT
from autoscout.source_feasibility import evaluate_source_feasibility
from autoscout.source_metadata import portable_source_metadata
from autoscout.source_page_identity import ParsedCapture
from autoscout.source_page_identity import eligible_ranking_rows
from autoscout.source_page_identity import incomplete_coverage_from_run
from autoscout.source_page_identity import incomplete_ranking_debug_for_page
from autoscout.source_page_identity import ranking_detail_fetch_plan
from autoscout.source_page_identity import ranking_mention_is_grounded
from autoscout.source_page_identity import ranking_rows
from autoscout.source_page_identity import validate_page_shape
from autoscout.source_page_identity import validate_ranking_contract_metadata
from autoscout.source_page_identity import validate_ranking_detail_pages
from autoscout.source_probe import probe_source_candidates
from autoscout.source_scaffold import ScaffoldError
from autoscout.source_scaffold import normalize_operator_metadata
from tests.door_fakes import DoorSeam
from tests.object_graph_support import size_of_graph

TRAILING: dict[str, Any] = {
    "ranking_author_role_format": "trailing-word",
    "ranking_author_roles": ["저", "편"],
    "ranking_author_ignored_roles": ["감수", "그림"],
    "ranking_author_excluded_roles": ["역"],
}
LENTICULAR: dict[str, Any] = {
    "ranking_author_role_format": "lenticular-bracket",
    "ranking_author_roles": ["著", "編著"],
    "ranking_author_ignored_roles": ["監修"],
    "ranking_author_excluded_roles": ["訳"],
}
SUFFIXES: dict[str, Any] = {"ranking_title_suffixes": ["新書", "ちくま新書", "幻冬舎新書"]}
EXCLUDED = "<excluded>"

# --- Parsing ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("declaration", "raw", "expected"),
    [
        (TRAILING, "황현필 저", "황현필"),
        (TRAILING, "이세환 , 윤영휘 , 허준 , 짱재 저", "이세환 / 윤영휘 / 허준 / 짱재"),
        (TRAILING, "이세환，윤영휘、허준 저", "이세환 / 윤영휘 / 허준"),
        (TRAILING, "최태성 저/ 이성원 감수", "최태성"),
        (TRAILING, "유발 하라리 저/ 다니엘 카사나브 그림/ 다비드 반데르묄렝 편/ 김명주 역", EXCLUDED),
        (TRAILING, "누군가 미상/ 김명주 역", EXCLUDED),
        (
            TRAILING,
            "교육트렌드 2027 집필팀 , 한민호 저 외 13명 정보 더 보기/감추기",
            "error: unknown contributor role '보기'",
        ),
        (TRAILING, "김명주 이역", "error: unknown contributor role '이역'"),
        (TRAILING, "한국의 역사", "error: unknown contributor role '역사'"),
        (TRAILING, "황현필", "error: unknown contributor role '황현필'"),
        (TRAILING, "저", "error: contributor role '저' has no name"),
        (TRAILING, "황현필 , 저", "error: contributor role '저' has no name"),
        (TRAILING, "황현필 저/", "error: a contributor group is empty"),
        (TRAILING, "이성원 감수", "error: no contributor with an author role"),
        (TRAILING, "", ""),
        (LENTICULAR, "林 真理子【著】", "林 真理子"),
        (LENTICULAR, "山口二郎/長谷部恭男", "山口二郎 / 長谷部恭男"),
        (LENTICULAR, "マルボー，ジョナサン【著】〈Ｍａｌｖｅａｕｘ，Ｊｏｎａｔｈａｎ〉", "マルボー，ジョナサン"),
        (LENTICULAR, "マルボー＜Ｍａｌ／ｖｅａｕｘ＞【著】", "マルボー"),
        (LENTICULAR, "甲／乙【著】／丙【監修】", "甲 / 乙"),
        (LENTICULAR, "甲【編著】", "甲"),
        (LENTICULAR, "甲/乙【著】/丙【訳】", EXCLUDED),
        (LENTICULAR, "甲【謎】/丙【訳】", EXCLUDED),
        (LENTICULAR, "甲【著訳】", "error: unknown contributor role '著訳'"),
        (LENTICULAR, "甲【著】/乙", "error: a contributor name follows the last role"),
        (LENTICULAR, "甲【著】乙", "error: contributor brackets cannot be read"),
        (LENTICULAR, "甲【著", "error: contributor brackets cannot be read"),
        (LENTICULAR, "甲【著】【監修】", "error: a contributor name has more than one role"),
        (LENTICULAR, "【著】", "error: a contributor name is missing or cannot be read"),
        (LENTICULAR, "甲【著】〈Ａ〉/乙〈Ｂ／Ｃ〉", "error: a contributor name follows the last role"),
        (LENTICULAR, "甲【著】 〈Ａ〉 ／乙＜Ｂ＞ 〈Ｃ〉 【著】", "甲 / 乙"),
        (LENTICULAR, "甲〈Ａ【訳】〉【著】", "甲"),
        (LENTICULAR, "Jean〈John〉 Dupont【著】", "error: a contributor name is missing or cannot be read"),
        (LENTICULAR, "Jean＜John＞ Dupont", "error: a contributor name is missing or cannot be read"),
        (LENTICULAR, "〈Ａ〉甲【著】", "error: a contributor name is missing or cannot be read"),
        (LENTICULAR, "甲【著】〈Ａ〉乙", "error: contributor brackets cannot be read"),
        (LENTICULAR, "甲〈Ａ〉乙/丙【訳】", EXCLUDED),
        (LENTICULAR, "甲〈Ａ【訳】〉乙【著】", "error: contributor brackets cannot be read"),
        (LENTICULAR, "甲〈Ａ", "error: a contributor name is missing or cannot be read"),
        (LENTICULAR, "丙【監修】", "error: no contributor with an author role"),
        ({}, "황현필 저", "황현필 저"),
    ],
)
def test_raw_author_fields_are_read_as_declared(declaration: dict[str, Any], raw: str, expected: str) -> None:
    read = RankingContributorDeclaration.from_source(declaration).contributors(raw)
    assert (EXCLUDED if read.excluded else f"error: {read.error}" if read.error else read.author) == expected


def test_a_row_without_an_author_role_is_allowed_where_the_author_is_optional() -> None:
    declaration = RankingContributorDeclaration.from_source(TRAILING)
    read = declaration.contributors("이성원 감수", author_optional=True)
    assert (read.author, read.excluded, read.error) == ("", False, "")
    assert declaration.contributors("이성원 미상", author_optional=True).error


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("欲張らない死に方 - 賢く老いるヒント ちくま新書", "欲張らない死に方 - 賢く老いるヒント"),
        ("新書の歴史 新書", "新書の歴史"),
        ("はじめての岩波新書", "はじめての岩波新書"),
        ("二重 ちくま新書 新書", "二重 ちくま新書"),
        ("ちくま新書", "ちくま新書"),
        ("新書 ちくま新書", "新書"),
    ],
)
def test_a_title_suffix_is_removed_once_at_a_word_boundary(title: str, expected: str) -> None:
    assert RankingContributorDeclaration.from_source(SUFFIXES).title(title) == expected


# --- Synthetic sources --------------------------------------------------------

DETAIL_LIST_URL = "https://books.example.test/history/"
PAGE_LIST_URL = "https://shinsho.example.test/weekly/"
ISBNS = ["9780306406157", "9780140328721", "9781861972712", "9780131103627", "9780262033848"]

OPERATOR = {
    "source_name": "Synthetic ranking",
    "country": "Japan",
    "market": "Japan",
    "expected_category": "nonfiction",
    "signal_family": "bestseller/ranking",
    "refresh_cadence": "weekly",
    "url_stability": "stable",
    "extraction_notes": "Rows only.",
    "lifecycle_note": "Onboarding issue #1272; the evaluation is reversible.",
    "notes": "Synthetic.",
}

# (raw title, raw author) in page order.
DETAIL_ROWS = [
    ("요즘 역사", "황현필 저"),
    ("번역된 책", "유발 하라리 저/ 김명주 역"),
    ("감수된 책", "최태성 , 이세환 저/ 이성원 감수"),
    ("교육트렌드", "한민호 저 외 13명"),
]
PAGE_ROWS = [
    ("生きる 幻冬舎新書", "林 真理子【著】"),
    ("訳された本 新書", "甲【著】/丙【訳】"),
    ("憲法を読む ちくま新書", "山口二郎/長谷部恭男"),
    ("不明な本 新書", "甲【謎】"),
    ("ぬりえ 新書", "乙【謎】"),
]


def _base(url: str, rows: list[tuple[str, str]], **overrides: Any) -> dict[str, Any]:
    return {
        "name": "Synthetic ranking",
        "family": "bestseller/ranking",
        "url": url,
        "active": True,
        "access_status": "open",
        "check_frequency": "weekly",
        "contract_family": "ranking-table",
        "metadata_ranking_table": True,
        "ranking_row_selector": ".row",
        "ranking_rank_source": "document_order",
        "ranking_title_selector": ".title",
        "ranking_author_selector": ".author",
        "ranking_category_marker": "Bestsellers",
        "ranking_expected_raw_row_count": len(rows),
        "expected_page_heading": "Bestsellers",
        "visible_title_selector": ".heading",
        "expected_signal_strength": "top ranking",
        "eligible_candidate_category": "adult nonfiction",
        **overrides,
    }


def _detail_source(**overrides: Any) -> dict[str, Any]:
    return {
        **_base(
            DETAIL_LIST_URL,
            DETAIL_ROWS,
            language="ko",
            ranking_reporting_period_undated=True,
            ranking_evidence_url="detail_page",
            ranking_detail_link_selector=".title",
            ranking_detail_url_pattern=r"https://books\.example\.test/goods/[0-9]+",
            ranking_detail_scope_selector=".product",
            ranking_detail_max_pages=4,
            ranking_detail_fields=["isbn", "category"],
            ranking_detail_identifier_selector=".isbn",
            ranking_detail_identifier_pattern="(?P<identifier>97[89][0-9]{10})",
            ranking_detail_category_selector=".category",
            ranking_detail_category_pattern="Category: (?P<category>[^<]+)",
            ranking_detail_category_allowlist=["History"],
            **TRAILING,
        ),
        **overrides,
    }


def _page_source(**overrides: Any) -> dict[str, Any]:
    return {
        **_base(
            PAGE_LIST_URL,
            PAGE_ROWS,
            language="ja",
            ranking_evidence_url="source_page",
            ranking_identifier_selector=".isbn",
            ranking_reporting_date_selector=".meta > .as-of",
            ranking_reporting_period_pattern=r"(?P<period>[0-9]{4}-[0-9]{2}-[0-9]{2})",
            ranking_reporting_period_date_format="%Y-%m-%d",
            ranking_reporting_period_max_age_days=14,
            # Matches the raw title, including its suffix.
            adult_nonfiction_exclusions=["ぬりえ 新書"],
            **LENTICULAR,
            **SUFFIXES,
        ),
        **overrides,
    }


def _detail_url(index: int) -> str:
    return f"https://books.example.test/goods/{index}"


def _detail_html(index: int) -> str:
    return (
        f'<div class="product"><span class="isbn">{ISBNS[index - 1]}</span>'
        '<span class="category">Category: History</span></div>'
    )


def _detail_list_html(rows: list[tuple[str, str]] = DETAIL_ROWS) -> str:
    return '<div class="heading">Bestsellers</div>' + "".join(
        f'<div class="row"><a class="title" href="{_detail_url(i)}">{title}</a><p class="author">{author}</p></div>'
        for i, (title, author) in enumerate(rows, start=1)
    )


def _page_list_html(rows: list[tuple[str, str]] = PAGE_ROWS) -> str:
    return (
        '<div class="heading">Bestsellers</div><div class="meta"><span class="as-of">2026-11-25</span></div>'
        + "".join(
            f'<div class="row"><p class="title">{title}</p><p class="author">{author}</p>'
            f'<span class="isbn" hidden>{ISBNS[i]}</span></div>'
            for i, (title, author) in enumerate(rows)
        )
    )


def _detail_capture(indexes: tuple[int, ...] = (1, 3)) -> dict[str, Any]:
    return {
        "source_page": DETAIL_LIST_URL,
        "resolved_url": DETAIL_LIST_URL,
        "reference_date": "2026-11-29",
        "html": _detail_list_html(),
        "detail_pages": [
            {
                "source_page": _detail_url(i),
                "detail_url": _detail_url(i),
                "resolved_url": _detail_url(i),
                "html": _detail_html(i),
            }
            for i in indexes
        ],
    }


def _page_capture() -> dict[str, Any]:
    return {
        "source_page": PAGE_LIST_URL,
        "resolved_url": PAGE_LIST_URL,
        "reference_date": "2026-11-29",
        "html": _page_list_html(),
    }


CASES = [
    pytest.param(_detail_source, _detail_capture, id="detail-route"),
    pytest.param(_page_source, _page_capture, id="source-page"),
]
CLEAN = {
    "ko": {1: ("요즘 역사", "황현필"), 3: ("감수된 책", "최태성 / 이세환")},
    "ja": {1: ("生きる", "林 真理子"), 3: ("憲法を読む", "山口二郎 / 長谷部恭男")},
}
RAW_ONLY = {
    "ko": ["번역된 책", "김명주", "교육트렌드", "외 13명", " 저", "감수<", "이성원"],
    "ja": ["訳された本", "丙", "不明な本", "【", "幻冬舎新書"],
}

# --- Declaration --------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, ""),
        ({"ranking_author_role_format": "first-word"}, "must be one of"),
        ({"ranking_author_role_format": ""}, "requires ranking_author_role_format"),
        ({"ranking_author_roles": []}, "requires at least one ranking_author_roles"),
        ({"ranking_author_roles": "저"}, "must contain non-empty strings"),
        ({"ranking_author_roles": ["저", " "]}, "must contain non-empty strings"),
        ({"ranking_author_roles": ["저", "저 "]}, "must not repeat a value"),
        ({"ranking_author_ignored_roles": ["역"]}, "must not repeat within or across"),
        ({"ranking_author_roles": ["지은 이"]}, "not one whole role word"),
        ({"ranking_author_role_format": "lenticular-bracket", "ranking_author_roles": ["【著】"]}, "whole role word"),
        ({"ranking_title_suffixes": [""]}, "must contain non-empty strings"),
        ({"ranking_author_selector": ""}, "ranking_author_role_format requires ranking_author_selector"),
        ({"ranking_title_selector": "", **SUFFIXES}, "ranking_title_suffixes requires ranking_title_selector"),
    ],
)
def test_declarations_fail_closed(overrides: dict[str, Any], expected: str) -> None:
    error = validate_ranking_contract_metadata(_detail_source(**overrides))
    assert expected in error if expected else error == ""


@pytest.mark.parametrize(
    ("conflict", "field"),
    [
        ({"ranking_request_method": "POST", "ranking_request_body": ["list=1"]}, "ranking_request_method POST"),
        ({"ranking_response_html_field": "html"}, "ranking_response_html_field"),
        (
            {
                "ranking_identity_url_template": "https://shinsho.example.test/{week}/",
                "ranking_identity_fields": ["week=week"],
            },
            "ranking_identity_url_template",
        ),
        ({"entry_scope_selector": ".list > .row"}, "entry_scope_selector"),
    ],
)
@pytest.mark.parametrize("dropped", [RANKING_CONTRIBUTOR_FIELDS[:-1], RANKING_CONTRIBUTOR_FIELDS[-1:]])
def test_a_route_that_shows_raw_rows_is_refused(
    conflict: dict[str, Any], field: str, dropped: tuple[str, ...], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = {key: value for key, value in _page_source(**conflict).items() if key not in dropped}
    expected = f"ranking contributor roles and title suffixes cannot be combined with {field}"
    undeclared = {key: value for key, value in source.items() if key not in RANKING_CONTRIBUTOR_FIELDS}
    assert validate_ranking_contract_metadata(undeclared) == ""
    (error,) = validate_config({"sources": [source]})
    assert error.endswith(expected)
    with pytest.raises(ScaffoldError, match=f"^{expected}$"):
        normalize_operator_metadata({**source, **OPERATOR})
    assert _probe(tmp_path, source, "ranking-table") == 2
    assert expected in capsys.readouterr().out
    if field == "entry_scope_selector":
        del source[field]
        assert _probe(tmp_path, source, "ranking-table", entry_scope_selectors=[conflict[field]]) == 2
        assert expected in capsys.readouterr().out


def test_an_explicit_get_request_is_not_refused() -> None:
    assert validate_ranking_contract_metadata(_page_source(ranking_request_method="GET")) == ""


@pytest.mark.parametrize(
    ("selector", "named"),
    [
        (".meta > .as-of", ""),
        (".meta > .title", "title"),
        (".heading", "heading"),
        (".Ranking-Row > .rank", "Ranking-Row, rank"),
        (".author > .identifier > .detail-link", "author, identifier, detail-link"),
    ],
)
def test_a_reporting_date_selector_must_not_use_the_class_names_of_the_clean_rows(selector: str, named: str) -> None:
    source = _page_source(ranking_reporting_date_selector=selector)
    error = validate_ranking_contract_metadata(source)
    expected = f"uses the class names of the clean rows: {named}" if named else ""
    assert error.endswith(expected) and bool(error) == bool(named)
    bare = {key: value for key, value in source.items() if key not in (*LENTICULAR, *SUFFIXES)}
    assert validate_ranking_contract_metadata(bare) == ""


def test_the_refused_class_names_are_those_the_model_input_renders() -> None:
    rendered = "".join(
        model_bounded_page_data(capture, 50_000, source=source)[0]["html"]
        for source, capture in ((_detail_source(), _detail_capture()), (_page_source(), _page_capture()))
    )
    assert set(re.findall(r'class="([^"]+)"', rendered)) - {"meta", "as-of"} == RANKING_MODEL_INPUT_CLASSES


def test_title_suffixes_may_be_declared_alone() -> None:
    source = {key: value for key, value in _page_source().items() if key not in LENTICULAR}
    assert validate_ranking_contract_metadata(source) == ""
    row = ranking_rows(_page_list_html(), source)[0]
    assert (row.title, row.author) == ("生きる", "林 真理子【著】")
    assert "生きる</span>" in model_bounded_page_data(_page_capture(), 50_000, source=source)[0]["html"]


def test_configuration_and_scaffold_accept_the_declarations_on_a_ranking_table_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert validate_config({"sources": [_page_source()]}) == []
    errors = validate_config({"sources": [{**_page_source(), "contract_family": "exact-book-list"}]})
    assert any("requires the ranking-table contract" in error for error in errors)

    # A legacy table without bounded rows would validate and clean nothing.
    legacy = {
        **{key: value for key, value in _page_source().items() if not key.startswith("ranking_")},
        "expected_table_headers": ["Rank", "Title"],
        "expected_visible_markers": ["Bestsellers"],
    }
    del legacy["contract_family"]
    assert validate_config({"sources": [legacy]}) == []
    for declared, expected in (
        (LENTICULAR, "ranking_author_role_format requires ranking_row_selector"),
        (SUFFIXES, "ranking_title_suffixes requires ranking_row_selector"),
        ({"ranking_author_roles": ["著"]}, "ranking_author_roles requires ranking_author_role_format"),
    ):
        (error,) = validate_config({"sources": [{**legacy, **declared}]})
        assert expected in error

    operator = {**_page_source(), **OPERATOR}
    normalized = normalize_operator_metadata(operator)
    for field in RANKING_CONTRIBUTOR_FIELDS:
        assert normalized[field] == operator[field]
    with pytest.raises(ScaffoldError, match="requires the ranking-table contract"):
        normalize_operator_metadata({**operator, "contract_family": "exact-book-list"})
    legacy_operator = {key: value for key, value in operator.items() if key not in _page_source()}
    with pytest.raises(ScaffoldError, match="ranking_title_suffixes requires"):
        normalize_operator_metadata({**legacy_operator, **legacy, **SUFFIXES})

    # The probe refuses them before any request.
    for metadata, family, expected in (
        (SUFFIXES, "generic", "requires the ranking-table contract"),
        ({**_page_source(), "ranking_author_role_format": ""}, "ranking-table", "requires ranking_author_role_format"),
    ):
        assert _probe(tmp_path, metadata, family) == 2
        assert expected in capsys.readouterr().out


def _probe(tmp_path: Path, metadata: dict[str, Any], family: str, **options: Any) -> int:
    return probe_source_candidates(
        [PAGE_LIST_URL],
        ["Synthetic"],
        ["bestseller/ranking"],
        contract_families=[family],
        contract_metadata=[metadata],
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
        **options,
    )


def test_the_probe_command_passes_every_option_to_the_first_candidate(monkeypatch: pytest.MonkeyPatch) -> None:
    parser = argparse.ArgumentParser()
    onboarding._register_probe_source_candidate(parser.add_subparsers())
    seen: dict[str, Any] = {}
    monkeypatch.setattr(onboarding, "probe_source_candidates", lambda *_args, **kwargs: seen.update(kwargs) or 0)
    command = ["probe-source-candidate", "--url", PAGE_LIST_URL, "--ranking-author-role-format", "lenticular-bracket"]
    for option, values in (
        ("--ranking-author-role", LENTICULAR["ranking_author_roles"]),
        ("--ranking-author-ignored-role", LENTICULAR["ranking_author_ignored_roles"]),
        ("--ranking-author-excluded-role", LENTICULAR["ranking_author_excluded_roles"]),
        ("--ranking-title-suffix", SUFFIXES["ranking_title_suffixes"]),
    ):
        for value in values:
            command += [option, value]
    onboarding._handle_probe_source_candidate(parser.parse_args(command))
    assert seen["contract_metadata"] == [{**LENTICULAR, **SUFFIXES}]


# --- Rows, fetch plan, model input, grounding, completeness -------------------


@pytest.mark.parametrize(("make_source", "make_capture"), CASES)
def test_every_consumer_agrees_on_the_clean_rows(make_source: Any, make_capture: Any) -> None:
    source, capture = make_source(), make_capture()
    clean = CLEAN[source["language"]]
    rows = ranking_rows(capture["html"], source)

    assert len(rows) == source["ranking_expected_raw_row_count"]
    assert validate_page_shape(source, capture, reference_date=date(2026, 11, 29)) == ""
    eligible = eligible_ranking_rows(rows, source)
    assert {int(row.rank): (row.title, row.author) for row in eligible} == clean
    assert [row.role_excluded for row in rows[:4]] == [False, True, False, False]
    assert rows[3].role_error
    assert capture_listing_row_count(source, capture) == len(clean)

    bounded, _debug = model_bounded_page_data(capture, 50_000, source=source)
    for title, author in clean.values():
        assert f'<span class="title">{title}</span><span class="author">{author}</span>' in bounded["html"]
    prompt = agent_extraction_prompt(source, capture, 50_000)
    captured_part = prompt.split("Captured configured list-page HTML")[1]
    assert not [text for text in RAW_ONLY[source["language"]] if text in captured_part]
    assert any("already applied" in rule for rule in extraction_contract(source)["rules"])

    for row in rows:
        detail = bool(row.detail_url)
        assert ranking_mention_is_grounded(
            capture["html"],
            title=row.title,
            primary_authors=[name for name in row.author.split(" / ") if name],
            isbn=ISBNS[int(row.rank) - 1],
            current_rank=row.rank,
            source_week="2026-11-29" if detail else "2026-11-25",
            ranking_source=source,
            detail_pages=_detail_capture((1, 2, 3, 4))["detail_pages"] if detail else None,
            evidence_url=row.detail_url,
            candidate_category="adult nonfiction",
        ) is (int(row.rank) in clean)


def test_an_excluded_or_unreadable_row_is_never_grounded_where_the_author_is_optional() -> None:
    source = _page_source(ranking_author_optional=True)
    for row in ranking_rows(_page_list_html(), source)[1::2]:
        assert not ranking_mention_is_grounded(
            _page_list_html(),
            title=row.title,
            primary_authors=[],
            isbn=row.identifier,
            current_rank=row.rank,
            source_week="2026-11-25",
            ranking_source=source,
        )


@pytest.mark.parametrize("term", ["ちくま新書", "ぬりえ"])
def test_a_title_excluded_row_is_neither_shown_nor_grounded(term: str) -> None:
    rows = [("生きる 幻冬舎新書", "林 真理子【著】"), ("ぬりえ ちくま新書", "乙【著】")]
    html = _page_list_html(rows)
    source = _page_source(ranking_expected_raw_row_count=2, adult_nonfiction_exclusions=[term])
    capture = {**_page_capture(), "html": html}

    assert capture_listing_row_count(source, capture) == 1
    assert "ぬりえ" not in model_bounded_page_data(capture, 50_000, source=source)[0]["html"]
    grounded = [
        ranking_mention_is_grounded(
            html,
            title=row.title,
            primary_authors=[row.author],
            isbn=row.identifier,
            current_rank=row.rank,
            source_week="2026-11-25",
            ranking_source=source,
        )
        for row in ranking_rows(html, source)
    ]
    assert grounded == [True, False]


def test_a_source_without_declarations_grounds_a_title_excluded_row_as_before() -> None:
    source = {key: value for key, value in _page_source().items() if key not in (*LENTICULAR, *SUFFIXES)}
    row = ranking_rows(_page_list_html(), source)[4]
    assert row not in eligible_ranking_rows([row], source)
    assert ranking_mention_is_grounded(
        _page_list_html(),
        title=row.title,
        primary_authors=[row.author],
        isbn=row.identifier,
        current_rank=row.rank,
        source_week="2026-11-25",
        ranking_source=source,
    )


def test_a_verified_author_is_looked_up_by_the_clean_title() -> None:
    record = f"""<searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">
    <numberOfRecords>1</numberOfRecords><records><record><recordData>
    <record xmlns="http://www.loc.gov/MARC21/slim"><controlfield tag="001">1395508348</controlfield>
    <datafield tag="020"><subfield code="a">{ISBNS[0]}</subfield></datafield>
    <datafield tag="100"><subfield code="a">Author, Sample</subfield><subfield code="4">aut</subfield></datafield>
    <datafield tag="245"><subfield code="a">生きる</subfield><subfield code="c">Sample Author</subfield></datafield>
    </record></recordData></record></records></searchRetrieveResponse>"""
    evidence = json.dumps([evidence_from_response(record, ISBNS[0], "生きる")])
    source = _page_source(ranking_expected_raw_row_count=1, ranking_author_evidence_json=evidence)
    html = _page_list_html([("生きる 幻冬舎新書", "")])

    (row,) = ranking_rows(html, source)
    assert (row.title, row.author, row.raw_title) == ("生きる", "Sample Author", "生きる 幻冬舎新書")
    assert validate_page_shape(source, {**_page_capture(), "html": html}, reference_date=date(2026, 11, 29)) == ""


def test_the_fetch_plan_and_detail_evidence_hold_only_eligible_rows() -> None:
    source = _detail_source(ranking_detail_max_pages=2)
    rows, error = ranking_detail_fetch_plan(source, _detail_list_html())
    assert error == ""
    assert [row.detail_url for row in rows] == [_detail_url(1), _detail_url(3)]
    assert validate_ranking_detail_pages(source, _detail_capture()) == ""
    assert "does not match surviving ranking rows 2" in validate_ranking_detail_pages(
        source, _detail_capture((1, 2, 3))
    )


def test_the_source_page_rows_carry_the_identifier_and_the_declared_date() -> None:
    html = model_bounded_page_data(_page_capture(), 50_000, source=_page_source())[0]["html"]
    assert f'<span class="identifier">{ISBNS[0]}</span>' in html
    assert '<div class="meta"><div class="as-of">2026-11-25</div></div>' in html


def test_the_model_input_of_a_source_without_declarations_is_the_page_html() -> None:
    source = {key: value for key, value in _page_source().items() if key not in (*LENTICULAR, *SUFFIXES)}
    assert model_bounded_page_data(_page_capture(), 50_000, source=source)[0]["html"] == _page_list_html()


@pytest.mark.parametrize(("make_source", "make_capture"), CASES)
def test_the_codex_extractor_reads_the_clean_rows(
    make_source: Any, make_capture: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, capture = make_source(), make_capture()
    sent: list[bytes] = []

    def run(self: Any, item: Any, batch_dir: Path, capture_bytes: bytes, *_args: Any, **_kwargs: Any) -> Any:
        sent.append(capture_bytes)
        return ExtractionAttempt(ExtractionStatus.UNAVAILABLE, False), None, None

    monkeypatch.setattr(CodexCliExtractionAgent, "_run_batch_call", run)
    path = tmp_path / "capture.json"
    path.write_text(json.dumps(capture, ensure_ascii=False), encoding="utf-8")
    item = {"source_url": source["url"], "source_metadata": portable_source_metadata(source)}
    agent = CodexCliExtractionAgent(timeout_seconds=5.0)
    agent.extract_with_timeout(item, path, tmp_path / "artifact.json", timeout_seconds=5.0)

    (body,) = sent
    text = body.decode("utf-8")
    assert not [raw for raw in RAW_ONLY[source["language"]] if raw in text]
    assert all(title in text and author in text for title, author in CLEAN[source["language"]].values())
    assert json.loads(text).get("detail_pages") == capture.get("detail_pages")
    # The retained capture stays the raw evidence.
    assert json.loads(path.read_text(encoding="utf-8")) == capture


@pytest.mark.parametrize(("make_source", "make_capture"), CASES)
@pytest.mark.parametrize("limit", [50_000, 400])
def test_the_model_input_is_cleaned_once(make_source: Any, make_capture: Any, limit: int) -> None:
    source, capture = make_source(), make_capture()
    bounded, _debug = model_bounded_page_data(capture, limit, source=source)
    assert model_bounded_page_data(bounded, limit, source=source)[0] == bounded
    if limit == 50_000:
        assert 'class="ranking-row"' in bounded["html"]
        # A page whose rows alone are clean still gets its detail pages reduced to their scopes.
        clean = clean_ranking_page_data(capture, source)
        assert clean_ranking_page_data(clean, source) is clean
        assert model_bounded_page_data(clean, limit, source=source)[0] == bounded
        assert all(page["scope_complete"] for page in bounded.get("detail_pages", []))


def test_a_detail_page_left_out_by_the_first_bounding_stays_left_out() -> None:
    source, capture = _detail_source(), _detail_capture()
    list_chars = len(model_bounded_page_data(capture, 50_000, source=source)[0]["html"])
    bounded, _debug = model_bounded_page_data(capture, list_chars + 10, source=source)
    again, _debug = model_bounded_page_data(bounded, 50_000, source=source)
    assert [page["omitted_from_model_input"] for page in again["detail_pages"]] == [True, True]
    assert again["detail_pages_complete"] is False


@pytest.mark.parametrize(("make_source", "make_capture"), CASES)
@pytest.mark.parametrize("claimed", ["bounded", "BOUNDED", "clean-rows"])
def test_a_capture_file_cannot_claim_to_be_clean(make_source: Any, make_capture: Any, claimed: str) -> None:
    source, capture = make_source(), make_capture()
    (field,) = set(clean_ranking_page_data(capture, source)) - set(capture)
    forged = json.loads(json.dumps({**capture, field: claimed}))
    expected = model_bounded_page_data(capture, 50_000, source=source)
    assert model_bounded_page_data(forged, 50_000, source=source) == expected
    # The stage itself never reaches a file.
    assert field not in clean_ranking_capture(forged, source)


# --- The collector from capture to accepted mentions ----------------------------

# Yes24 shape: a detail route, several authors in one group, a reviser and a translation.
YES24_ROWS = [
    ("전쟁의 역사", "이세환 , 윤영휘 저/ 이성원 감수"),
    ("번역된 책", "유발 하라리 저/ 김명주 역"),
    ("요즘 역사", "황현필 저"),
]
YES24_CLEAN = [("1", "전쟁의 역사", ["이세환", "윤영휘"]), ("3", "요즘 역사", ["황현필"])]
# Kinokuniya shape: tie ranks, bare names, a foreign form, a series suffix and a translation.
KINOKUNIYA_ROWS = [
    ("1", "生きる 幻冬舎新書", "林 真理子【著】"),
    ("2", "憲法を読む ちくま新書", "山口二郎/長谷部恭男"),
    ("2", "黒人の歴史 新書", "マルボー，ジョナサン【著】〈Ｍａｌｖｅａｕｘ，Ｊｏｎａｔｈａｎ〉"),
    ("4", "訳された本 新書", "甲野 太郎【著】/丙山 花子【訳】"),
]
KINOKUNIYA_CLEAN = [
    ("1", "生きる", ["林 真理子"]),
    ("2", "憲法を読む", ["山口二郎", "長谷部恭男"]),
    ("2", "黒人の歴史", ["マルボー，ジョナサン"]),
]


def _yes24() -> tuple[dict[str, Any], dict[str, str]]:
    source = _detail_source(ranking_expected_raw_row_count=len(YES24_ROWS))
    details = {_detail_url(i): _detail_html(i) for i in (1, 3)}
    return source, {DETAIL_LIST_URL: _detail_list_html(YES24_ROWS), **details}


def _kinokuniya() -> tuple[dict[str, Any], dict[str, str]]:
    source = _page_source(
        ranking_expected_raw_row_count=len(KINOKUNIYA_ROWS),
        ranking_rank_source="selector",
        ranking_rank_selector=".place",
        adult_nonfiction_exclusions=[],
    )
    rows = "".join(
        f'<div class="row"><b class="place">{rank}</b><p class="title">{title}</p><p class="author">{author}</p>'
        f'<span class="isbn" hidden>{ISBNS[i]}</span></div>'
        for i, (rank, title, author) in enumerate(KINOKUNIYA_ROWS)
    )
    head = '<div class="heading">Bestsellers</div><div class="meta"><span class="as-of">2026-11-25</span></div>'
    return source, {PAGE_LIST_URL: head + rows}


MARKET_CASES = [
    pytest.param(_yes24, YES24_CLEAN, (2, "번역된 책", "유발 하라리"), id="trailing-word-detail-route"),
    pytest.param(_kinokuniya, KINOKUNIYA_CLEAN, (4, "訳された本", "甲野 太郎"), id="lenticular-bracket-source-page"),
]


def _stub_answer(source: dict[str, Any], shown: str, clean: list[Any], extra: list[Any]) -> list[dict[str, Any]]:
    """Answer with exactly the rows the extractor is shown, plus the rows in *extra*."""
    read = re.findall(
        r'<div class="ranking-row"><span class="rank">([^<]*)</span><span class="title">([^<]*)</span>'
        r'<span class="author">([^<]*)</span>(?:<span class="identifier">([^<]*)</span>)?'
        r'(?:<a class="detail-link" href="([^"]*)">)?',
        shown,
    )
    assert [(rank, title, author.split(" / ")) for rank, title, author, _isbn, _url in read] == clean
    mentions = []
    for rank, title, author, isbn, url in read:
        mention = _mention(source, int(rank), title, author)
        mention["isbn"] = isbn or ISBNS[int(rank) - 1]
        mention["evidence_url"] = url or source["url"]
        mentions.append(mention)
    return [*mentions, *(_mention(source, *row) for row in extra)]


@pytest.mark.parametrize(("market", "clean", "excluded"), MARKET_CASES)
def test_the_real_backend_collects_the_clean_rows_of_a_captured_page(
    door_seam: DoorSeam, market: Any, clean: list[Any], excluded: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, pages = market()
    prompts: list[str] = []

    def opener(request: Any, timeout: float) -> _Response:
        if request.data is None:
            return _Response(request.full_url, pages[request.full_url])
        prompt = json.loads(request.data)["messages"][1]["content"]
        prompts.append(prompt)
        # The translated row with a clean-looking value, as a model that knew the book would return it.
        answer = {"mentions": _stub_answer(source, _shown(prompt), clean, [excluded])}
        return _Response(request.full_url, json.dumps({"choices": [{"message": {"content": json.dumps(answer)}}]}))

    # The pages through the Web Door, the model call through the real backend's own opener (#1393).
    door_seam.opener(opener)
    monkeypatch.setattr(agent_backends, "urlopen", opener)
    monkeypatch.setenv("AUTOSCOUT_TEST_MODEL_KEY", "synthetic")
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    result = SourceCollection(config_path, tmp_path / "run", "2026-11-29", RankingFreshnessLedger()).collect(
        [
            {
                **source,
                "extraction_method": "agent-extraction-live",
                "enable_live": True,
                "extraction_backend": "real",
                "enable_real_backend": True,
                "credential_env": "AUTOSCOUT_TEST_MODEL_KEY",
            }
        ]
    )

    (run,) = result.source_runs
    assert run["status"] == "collected", run
    (prompt,) = prompts
    assert not [text for text in ("【", "〈", " 저", "번역된 책", "訳された本", "新書") if text in _shown(prompt)]
    if source["language"] == "ko":
        assert all(isbn in prompt for isbn in (ISBNS[0], ISBNS[2]))
        assert "detail_pages_complete=true" in prompt
    got = [(str(m["current_rank"]), m["title"], m["primary_authors"]) for m in result.source_mentions]
    assert got == clean
    (drop,) = run["debug_metadata"]["drop_reasons"]
    assert drop["title"] == excluded[1]


def _shown(prompt: str) -> str:
    """The page part of a prompt, without the contract before it."""
    return prompt.split("Captured configured list-page HTML")[1]


@pytest.mark.parametrize(("market", "clean", "excluded"), MARKET_CASES)
def test_a_manual_codex_extraction_reads_the_clean_copy_and_is_validated_against_the_capture(
    door_seam: DoorSeam, market: Any, clean: list[Any], excluded: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    source, pages = market()
    door_seam.opener(lambda request, timeout: _Response(request.full_url, pages[request.full_url]))
    config_path = tmp_path / "config.json"
    live = {**source, "extraction_method": "agent-extraction-live", "enable_live": True}
    config_path.write_text(json.dumps({"sources": [live]}, ensure_ascii=False), encoding="utf-8")
    run_dir = tmp_path / "run"
    worklist = prepare_codex_extraction_worklist(config_path, run_dir, "2026-11-29", live=True)

    (item,) = worklist.work_items
    raw_path = run_dir / item["capture_file"]
    copy_name = item["extractor_input_file"]
    raw, shown = raw_path.read_text(encoding="utf-8"), (run_dir / copy_name).read_text(encoding="utf-8")
    assert excluded[1] in raw and excluded[1] not in shown
    contract = item["extraction_contract"]
    assert contract["capture_file"] == copy_name
    assert any(copy_name in rule for rule in contract["rules"])
    assert not any(item["capture_file"] in rule for rule in contract["rules"])
    # The copy is never read as evidence.
    assert [path.name for path in run_dir.glob("codex-capture-*.json")] == [item["capture_file"]]

    bound = {
        **item,
        "operation_id": "op",
        "capture_sha256": hashlib.sha256(raw_path.read_bytes()).hexdigest(),
    }
    # The automatic extraction builds the same copy from the capture.
    sent: list[bytes] = []

    def run(self: Any, item: Any, batch_dir: Path, capture_bytes: bytes, *_args: Any, **_kwargs: Any) -> Any:
        sent.append(capture_bytes)
        return ExtractionAttempt(ExtractionStatus.UNAVAILABLE, False), None, None

    monkeypatch.setattr(CodexCliExtractionAgent, "_run_batch_call", run)
    CodexCliExtractionAgent(timeout_seconds=5.0).extract_with_timeout(
        bound, raw_path, run_dir / "unused.json", timeout_seconds=5.0
    )
    assert json.loads(sent[0]) == json.loads(shown)

    # The artifact also names the translated row, which the collector refuses against the raw capture.
    envelope = {key: bound[key] for key in ("source_name", "source_url", "operation_id", "capture_sha256")}
    entries = _stub_answer(source, json.loads(shown)["html"], clean, [excluded])
    artifact = run_dir / item["expected_extraction_file"]
    artifact.write_text(json.dumps({**envelope, "entries": entries}), encoding="utf-8")
    validation = validate_extraction_artifact(artifact, bound, raw_path)
    assert (validation.valid, validation.dropped_rows) == (True, ())

    replay = {
        **source,
        "extraction_method": "codex-extraction-replay",
        "source_page_fixture_file": item["capture_file"],
        "extraction_response_file": item["expected_extraction_file"],
        "codex_artifact_dir": str(run_dir),
    }
    result = SourceCollection(config_path, run_dir, "2026-11-29", RankingFreshnessLedger()).collect([replay])
    assert result.source_runs[0]["status"] == "collected", result.source_runs
    got = [(str(m["current_rank"]), m["title"], m["primary_authors"]) for m in result.source_mentions]
    assert got == clean
    (drop,) = result.source_runs[0]["debug_metadata"]["drop_reasons"]
    assert drop["title"] == excluded[1]


def test_the_worklist_of_a_source_without_declarations_names_only_the_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _install_site(monkeypatch)
    source = {key: value for key, value in _page_source().items() if key not in (*LENTICULAR, *SUFFIXES)}
    config_path = tmp_path / "config.json"
    live = {**source, "extraction_method": "agent-extraction-live", "enable_live": True}
    config_path.write_text(json.dumps({"sources": [live]}, ensure_ascii=False), encoding="utf-8")
    (item,) = prepare_codex_extraction_worklist(config_path, tmp_path / "run", "2026-11-29", live=True).work_items
    assert "extractor_input_file" not in item
    assert item["extraction_contract"]["capture_file"] == item["capture_file"]
    assert not list((tmp_path / "run").glob("extractor-input-*"))


def test_the_fingerprint_covers_every_raw_row_whatever_is_declared() -> None:
    source = _detail_source()
    bare = {key: value for key, value in source.items() if key not in TRAILING}
    html = _detail_list_html()
    assert ranking_row_fingerprint(ranking_rows(html, source)) == ranking_row_fingerprint(ranking_rows(html, bare))
    moved = _detail_list_html([DETAIL_ROWS[0], ("다른 번역", "누구 역"), *DETAIL_ROWS[2:]])
    assert ranking_row_fingerprint(ranking_rows(html, source)) != ranking_row_fingerprint(ranking_rows(moved, source))


# --- Weekly run ---------------------------------------------------------------


class _Response:
    def __init__(self, url: str, body: str) -> None:
        self._url, self._body = url, body.encode("utf-8")
        self.headers: dict[str, str] = {}

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def geturl(self) -> str:
        return self._url

    def getheader(self, _name: str, default: str = "") -> str:
        return default


def _install_site(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    pages = {
        DETAIL_LIST_URL: _detail_list_html(),
        PAGE_LIST_URL: _page_list_html(),
        **{_detail_url(i): _detail_html(i) for i in (1, 3)},
    }
    calls: list[str] = []

    def opener(request: Any, timeout: float) -> _Response:
        calls.append(request.full_url)
        return _Response(request.full_url, pages[request.full_url])

    DoorSeam(monkeypatch).opener(opener)
    return calls


def _mention(source: dict[str, Any], rank: int, title: str, author: str) -> dict[str, Any]:
    detail = source["ranking_evidence_url"] == "detail_page"
    return {
        "title": title,
        "primary_authors": author.split(" / "),
        "isbn": ISBNS[rank - 1],
        "current_rank": rank,
        "source_week": "2026-11-25",
        "source_url": source["url"],
        "evidence_url": _detail_url(rank) if detail else source["url"],
        "signal_type": "bestseller/ranking",
        "signal_strength": "top ranking",
        "candidate_category": "adult nonfiction",
        "evidence_note": f"Rank {rank} in the list.",
        "english_title": f"Book {rank}",
        "search_translation": f"Книга {rank}",
        "author_transliteration_note": f"Автор {rank}",
    }


@pytest.mark.parametrize(
    ("source", "left_out"),
    [
        pytest.param(_detail_source(), ["교육트렌드"], id="detail-route"),
        pytest.param(_page_source(), ["不明な本"], id="source-page"),
    ],
)
def test_a_weekly_run_collects_the_eligible_rows_and_names_the_unreadable_one(
    source: dict[str, Any], left_out: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = _install_site(monkeypatch)
    clean = CLEAN[source["language"]]
    raw_rows = DETAIL_ROWS if source["language"] == "ko" else PAGE_ROWS
    mentions = [_mention(source, rank, title, author) for rank, (title, author) in clean.items()]
    # The extractor also returns the excluded and the unreadable row: neither is accepted.
    mentions += [_mention(source, rank, *raw_rows[rank - 1]) for rank in (2, 4)]
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    result = SourceCollection(config_path, tmp_path / "run", "2026-11-29", RankingFreshnessLedger()).collect(
        [
            {
                **source,
                "extraction_method": "agent-extraction-live",
                "enable_live": True,
                "extraction_backend": "fake",
                "fake_extraction_response": {"mentions": mentions},
            }
        ]
    )

    (run,) = result.source_runs
    assert run["status"] == "collected", run
    assert [(mention["title"], " / ".join(mention["primary_authors"])) for mention in result.source_mentions] == list(
        clean.values()
    )
    coverage = incomplete_coverage_from_run(run)
    assert coverage is not None
    assert coverage["left_out_titles"] == left_out
    count = len(raw_rows)
    assert (coverage["observed_rows"], coverage["expected_rows"]) == (count - 1, count)
    assert "1 row was left out" in run["reason"]
    if source["language"] == "ko":
        assert calls == [DETAIL_LIST_URL, _detail_url(1), _detail_url(3)]


def test_left_out_rows_join_a_short_list_and_skipped_detail_pages() -> None:
    source = _detail_source(
        ranking_expected_raw_row_count=6, ranking_accept_incomplete=True, ranking_detail_max_failed_pages=1
    )
    skip = {"rank": "3", "title": "감수된 책", "detail_url": _detail_url(3), "reason": "HTTP 500"}
    debug = incomplete_ranking_debug_for_page(source, {**_detail_capture((1,)), "detail_pages_skipped": [skip]})
    assert debug["left_out_titles"] == ["감수된 책", "교육트렌드"]
    assert (debug["raw_row_count"], debug["expected_raw_row_count"]) == (2, 6)
    assert debug["role_error_rows"] == [
        {"rank": "4", "title": "교육트렌드", "reason": "unknown contributor role '13명'"}
    ]


def test_a_page_whose_every_readable_row_errors_fails_closed(
    door_seam: DoorSeam, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _page_source(ranking_expected_raw_row_count=2)
    for rows in ([("甲", "甲【謎】"), ("乙", "乙【謎】")], [("甲", "甲【謎】"), ("乙", "乙【訳】")]):
        error = validate_page_shape(
            source, {**_page_capture(), "html": _page_list_html(rows)}, reference_date=date(2026, 11, 29)
        )
        assert "no ranking row has readable contributor roles" in error
        assert "row 1: unknown contributor role '謎'" in error
    door_seam.opener(lambda request, timeout: _Response(request.full_url, _detail_list_html([("갑", "갑 미상")])))
    with pytest.raises(collectors.CollectorRunError, match="no ranking row has readable contributor roles"):
        fetch_agent_source_page(
            Path("."), Path("."), _detail_source(ranking_expected_raw_row_count=1), reference_date=date(2026, 11, 29)
        )


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param([("甲 新書", "甲【訳】"), ("乙 新書", "乙【訳】")], id="every-row-role-excluded"),
        pytest.param([("ぬりえ 新書", "甲【著】"), ("ぬりえ 新書", "乙【著】")], id="every-row-title-excluded"),
    ],
)
def test_a_list_with_every_row_excluded_is_an_empty_extraction(
    door_seam: DoorSeam, rows: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    door_seam.opener(lambda request, timeout: _Response(request.full_url, _page_list_html(rows)))
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    source = {
        **_page_source(ranking_expected_raw_row_count=2),
        "extraction_method": "agent-extraction-live",
        "enable_live": True,
        "extraction_backend": "fake",
        "fake_extraction_response": {"mentions": []},
    }
    result = SourceCollection(config_path, tmp_path / "run", "2026-11-29", RankingFreshnessLedger()).collect([source])
    (run,) = result.source_runs
    assert run["status"] == "failed", run
    assert result.source_mentions == []


# --- Probe and replay fixtures ------------------------------------------------


def _evidence(source: dict[str, Any], capture: dict[str, Any]) -> dict[str, Any]:
    return {
        **capture,
        "collection_mode": "source-candidate-probe",
        "source_url": source["url"],
        "head_status": 200,
        "get_status": 200,
        "source_name": source["name"],
        "signal_family": source["family"],
        "contract_family": "ranking-table",
        "contract_metadata": source,
    }


@pytest.mark.parametrize(
    ("make_source", "make_capture", "reason"),
    [
        (_detail_source, _detail_capture, "ranking row 4: unknown contributor role '13명'"),
        (_page_source, _page_capture, "ranking row 4: unknown contributor role '謎'"),
    ],
)
def test_the_probe_rejects_an_unknown_role_by_row_and_role(make_source: Any, make_capture: Any, reason: str) -> None:
    verdict = evaluate_source_feasibility(make_source(), _evidence(make_source(), make_capture()))
    assert (verdict.outcome, verdict.reason) == (OUTCOME_REJECT, reason)


@pytest.mark.parametrize(
    ("source", "missing"),
    [
        (_page_source(), "title"),
        (_page_source(), "identifier"),
        (_page_source(ranking_rank_source="selector", ranking_rank_selector=".rank"), "rank"),
        (_detail_source(), "title"),
    ],
)
def test_the_probe_checks_the_shape_of_a_role_excluded_row(source: dict[str, Any], missing: str) -> None:
    detail = source["language"] == "ko"
    rows = (
        [("요즘 역사", "황현필 저"), ("번역된 책", "김명주 역")]
        if detail
        else [("生きる 新書", "甲【著】"), ("訳された本", "丙【訳】")]
    )
    source = {**source, "ranking_expected_raw_row_count": 2}
    html = _detail_list_html(rows) if detail else _page_list_html(rows)
    if missing == "rank":
        html = html.replace('<div class="row">', '<div class="row"><b class="rank">1</b>', 1)
        html = html.replace('<div class="row"><p', '<div class="row"><b class="rank"></b><p', 1)
    capture = {**(_detail_capture((1,)) if detail else _page_capture()), "html": html}
    broken = html.replace(rows[1][0], "") if missing == "title" else html.replace(ISBNS[1], "")

    if missing != "rank":
        assert evaluate_source_feasibility(source, _evidence(source, capture)).outcome == OUTCOME_ACCEPT
    verdict = evaluate_source_feasibility(source, _evidence(source, {**capture, "html": broken}))
    assert verdict.outcome == OUTCOME_REJECT
    assert verdict.reason.startswith(f"ranking row missing {missing}")


@pytest.mark.parametrize(("make_source", "make_capture"), CASES)
def test_the_replay_fixture_keeps_the_raw_text_and_parses_to_the_same_rows(make_source: Any, make_capture: Any) -> None:
    # A probe is accepted once no role is unknown.
    excluded = ["역", "13명"] if make_source is _detail_source else ["訳", "謎"]
    source, capture = make_source(ranking_author_excluded_roles=excluded), make_capture()
    clean = CLEAN[source["language"]]
    verdict = evaluate_source_feasibility(source, _evidence(source, capture))
    assert verdict.outcome == OUTCOME_ACCEPT
    assert [(sample.title, sample.author) for sample in verdict.samples] == list(clean.values())

    helper = {
        "version": 1,
        "source_url": source["url"],
        "language": source["language"],
        "entries": [
            {
                "title": title,
                "author": author,
                "evidence_url": _detail_url(rank) if source["language"] == "ko" else source["url"],
                "english_title": f"Book {rank}",
                "search_translation": f"Книга {rank}",
                "author_transliteration_note": f"Автор {rank}",
            }
            for rank, (title, author) in clean.items()
        ],
    }
    pair = build_replay_fixture_pair(
        source["url"],
        "synthetic",
        _evidence(source, capture),
        signal_strength="top ranking",
        candidate_category="adult nonfiction",
        language=source["language"],
        helper_metadata=helper,
    )

    original, generated = ranking_rows(capture["html"], source), ranking_rows(pair.page["html"], source)
    for row, copy in zip(original, generated, strict=True):
        assert row.raw_author and row.raw_author in pair.page["html"]
        assert (row.raw_title, row.raw_author) == (copy.raw_title, copy.raw_author)
        assert (row.rank, row.title, row.author) == (copy.rank, copy.title, copy.author)
        assert row.role_excluded == copy.role_excluded
    assert [(m["title"], " / ".join(m["primary_authors"])) for m in pair.extraction["mentions"]] == list(clean.values())


def test_a_duplicate_identifier_keeps_the_representative_row() -> None:
    rows = [("同じ本 新書", "甲【著】"), ("同じ本 新書", "丙【訳】")]
    html = _page_list_html(rows).replace(ISBNS[1], ISBNS[0])
    source = _page_source(ranking_expected_raw_row_count=2)
    helper = {
        "version": 1,
        "source_url": source["url"],
        "language": "ja",
        "entries": [
            {
                "title": "同じ本",
                "author": "甲",
                "evidence_url": source["url"],
                "english_title": "Same Book",
                "search_translation": "Та же книга",
                "author_transliteration_note": "Ко",
            }
        ],
    }
    pair = build_replay_fixture_pair(
        source["url"],
        "synthetic",
        _evidence(source, {**_page_capture(), "html": html}),
        signal_strength="top ranking",
        candidate_category="adult nonfiction",
        language="ja",
        helper_metadata=helper,
    )
    assert [mention["current_rank"] for mention in pair.extraction["mentions"]] == ["1"]


@pytest.mark.parametrize("read_before", [False, True], ids=["nothing kept", "list kept"])
def test_a_declaration_in_a_tuple_is_refused_whatever_rows_were_kept(read_before: bool) -> None:
    listed = {key: value for key, value in _page_source().items() if key not in LENTICULAR}
    as_tuple = {**listed, "ranking_title_suffixes": tuple(listed["ranking_title_suffixes"])}
    page = _page_list_html()
    source_page_identity._recent_ranking_rows.cache_clear()
    capture = ParsedCapture(page, PAGE_LIST_URL)
    if read_before:
        assert ranking_rows(page, listed) == capture.ranking_rows(listed, None)

    with pytest.raises(ValueError, match="ranking_title_suffixes must contain non-empty strings"):
        ranking_rows(page, as_tuple)
    with pytest.raises(ValueError, match="ranking_title_suffixes must contain non-empty strings"):
        capture.ranking_rows(as_tuple, None)
    source_page_identity._recent_ranking_rows.cache_clear()


def test_the_kept_rows_do_not_follow_a_declaration_the_caller_changes_afterwards() -> None:
    cache = source_page_identity._recent_ranking_rows
    page = _page_list_html()
    source = _page_source()
    cache.cache_clear()
    rows = ranking_rows(page, source)
    weight = size_of_graph(cache)

    source["notes"] = "n" * 2**20
    del source["ranking_title_suffixes"]

    assert size_of_graph(cache) == weight
    changed = ranking_rows(page, source)
    assert cache.cache_info().misses == 2
    assert changed == source_page_identity._parsed_ranking_rows(page, source, None) != rows
    assert ranking_rows(page, _page_source()) == rows
    assert cache.cache_info().hits == 1
    cache.cache_clear()

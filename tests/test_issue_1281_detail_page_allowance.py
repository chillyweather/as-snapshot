"""Offline tests for issue #1281, a detail route that declares its per-page time allowance.

Yes24 product pages take about 9.4s each on the run server, and the default
allowance of 3s per declared page fails that route closed. A route may declare
``ranking_detail_page_allowance_seconds`` instead. The clock and the opener are
injected: no test here waits or makes a network request.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest
from test_confirmed_ranking_onboarding import RANKING_METADATA as PREVIEW_RANKING_METADATA
from test_confirmed_ranking_onboarding import _isbn
from test_confirmed_ranking_onboarding import _ranking_case
from test_issue_338_source_scaffold import METADATA as GENERIC_METADATA
from test_issue_338_source_scaffold import RANKING_HEADING
from test_issue_338_source_scaffold import RANKING_METADATA
from test_issue_338_source_scaffold import SOURCE_URL
from test_issue_338_source_scaffold import _call
from test_issue_338_source_scaffold import _ranking_evidence
from test_issue_338_source_scaffold import _ranking_helper_metadata
from test_issue_338_source_scaffold import _ranking_isbn
from test_issue_338_source_scaffold import _ready_case
from test_issue_339_source_onboarding import _args
from test_issue_339_source_onboarding import _base_repo
from test_issue_339_source_onboarding import _init_git
from test_issue_339_source_onboarding import _snapshot_tree
from test_issue_717_capture_wall_clock_bounds import RUN_DATE
from test_issue_717_capture_wall_clock_bounds import FakeClock
from test_issue_717_capture_wall_clock_bounds import FakeResponse
from test_issue_717_capture_wall_clock_bounds import detail_html
from test_issue_717_capture_wall_clock_bounds import detail_route_source
from test_issue_717_capture_wall_clock_bounds import list_html
from test_issue_717_capture_wall_clock_bounds import run_status
from test_issue_717_capture_wall_clock_bounds import single_page_source
from test_issue_717_capture_wall_clock_bounds import write_config

from autoscout.__main__ import main
from autoscout.cli import onboarding
from autoscout.codex_recovery import ProductionCodexCaptureAdapter
from autoscout.config import resolve_weekly_portfolio
from autoscout.config import validate_config
from autoscout.ranking_detail_route import RANKING_DETAIL_MAX_PAGES
from autoscout.ranking_detail_route import RANKING_DETAIL_MAX_ROUTE_ALLOWANCE_SECONDS
from autoscout.ranking_detail_route import RankingDetailRoute
from autoscout.ranking_detail_route import validate_ranking_detail_route
from autoscout.runtime_budget import CAPTURE_DETAIL_PAGE_ALLOWANCE_SECONDS
from autoscout.runtime_budget import CAPTURE_RUNTIME_BUDGET_SECONDS
from autoscout.runtime_budget import CAPTURE_SOURCE_RETRY_TIMEOUT_SECONDS
from autoscout.runtime_budget import CAPTURE_SOURCE_TIMEOUT_SECONDS
from autoscout.runtime_budget import capture_runtime_budget_for
from autoscout.runtime_budget import capture_source_allowance_for
from autoscout.source_feasibility import evaluate_source_feasibility
from autoscout.source_metadata import RANKING_FIELD_SPECS_BY_NAME
from autoscout.source_onboarding_policy import SourceOnboardingError
from autoscout.source_onboarding_policy import build_metadata
from autoscout.source_probe import probe_source_candidates
from autoscout.source_scaffold import ScaffoldError
from autoscout.source_scaffold import normalize_operator_metadata
from tests.door_fakes import DoorSeam

FIELD = "ranking_detail_page_allowance_seconds"
MAX_PAGES = 24
LIST_SECONDS = 9.9
PAGE_SECONDS = 9.4
ROWS_READ = 12


def slow_source(allowance: Any = 12, *, rows: int = ROWS_READ) -> dict[str, Any]:
    """A route of 24 declared pages, like Yes24's."""
    return {**detail_route_source(rows=rows, max_pages=MAX_PAGES), FIELD: allowance}


def undeclared_source() -> dict[str, Any]:
    return detail_route_source(rows=ROWS_READ, max_pages=MAX_PAGES)


# --- Declaration --------------------------------------------------------------


@pytest.mark.parametrize("value", [4, 12, 15])
def test_a_whole_number_of_seconds_above_the_default_is_accepted(value: int) -> None:
    source = slow_source(value)
    assert validate_ranking_detail_route(source) == ""
    assert validate_config({"sources": [source]}) == []
    route = RankingDetailRoute.from_source(source)
    assert route is not None and route.page_allowance_seconds == value


@pytest.mark.parametrize(
    "value, expected",
    [
        (-1, "must be an integer above 3"),
        (0, "must be an integer above 3"),
        (3, "must be an integer above 3"),
        (True, "must be an integer above 3"),
        (False, "must be an integer above 3"),
        (4.0, "must be an integer above 3"),
        (12.5, "must be an integer above 3"),
        (float("nan"), "must be an integer above 3"),
        ("12", "must be an integer above 3"),
        ("", "must be an integer above 3"),
        (None, "must be an integer above 3"),
        ([], "must be an integer above 3"),
        (16, "must not exceed 15"),
        (10**400, "must not exceed 15"),
    ],
)
def test_a_malformed_or_unbounded_value_is_refused_and_never_grows_a_budget(value: Any, expected: str) -> None:
    source = slow_source(value)
    assert expected in validate_ranking_detail_route(source)
    assert validate_config({"sources": [source]})
    # A path that reads the declaration without validating it keeps the default.
    route = RankingDetailRoute.from_source(source)
    assert route is not None and route.page_allowance_seconds == CAPTURE_DETAIL_PAGE_ALLOWANCE_SECONDS
    assert capture_runtime_budget_for([source]) == capture_runtime_budget_for([undeclared_source()])


@pytest.mark.parametrize("value", [12, 0, -1, True, False, 4.5, "12", "", None, []])
def test_without_a_detail_route_every_value_is_refused(value: Any) -> None:
    """Like the sibling fields: 0 is a declaration, null and blank are a wrong type."""
    for field in (FIELD, "ranking_detail_max_failed_pages"):
        assert validate_config({"sources": [{**single_page_source(), field: value}]})


def test_a_value_alone_names_the_missing_route() -> None:
    (error,) = validate_config({"sources": [{**single_page_source(), FIELD: 12}]})
    assert "ranking detail route is missing: ranking_detail_link_selector" in error


@pytest.mark.parametrize("max_pages, value", [(40, 15), (50, 12), (150, 4)])
def test_a_route_may_cost_as_much_as_the_longest_default_route(max_pages: int, value: int) -> None:
    source = {**detail_route_source(rows=1, max_pages=max_pages), FIELD: value}
    assert max_pages * value == RANKING_DETAIL_MAX_ROUTE_ALLOWANCE_SECONDS
    assert RANKING_DETAIL_MAX_ROUTE_ALLOWANCE_SECONDS == (
        RANKING_DETAIL_MAX_PAGES * CAPTURE_DETAIL_PAGE_ALLOWANCE_SECONDS
    )
    assert validate_ranking_detail_route(source) == ""
    assert validate_config({"sources": [source]}) == []
    assert capture_source_allowance_for(source, CAPTURE_SOURCE_TIMEOUT_SECONDS) == 610


@pytest.mark.parametrize("max_pages, value", [(41, 15), (55, 11), (151, 4), (200, 15)])
def test_a_route_that_would_cost_more_is_refused_and_keeps_the_default(max_pages: int, value: int) -> None:
    source = {**detail_route_source(rows=1, max_pages=max_pages), FIELD: value}
    expected = f"ranking_detail_max_pages times {FIELD} must not exceed 600"
    assert validate_ranking_detail_route(source) == expected
    (error,) = validate_config({"sources": [source]})
    assert expected in error
    route = RankingDetailRoute.from_source(source)
    assert route is not None and route.page_allowance_seconds == CAPTURE_DETAIL_PAGE_ALLOWANCE_SECONDS
    assert capture_source_allowance_for(source, CAPTURE_SOURCE_TIMEOUT_SECONDS) == 10 + max_pages * 3


def test_the_longest_route_stays_valid_without_the_declaration() -> None:
    source = detail_route_source(rows=1, max_pages=RANKING_DETAIL_MAX_PAGES)
    assert validate_config({"sources": [source]}) == []
    assert capture_source_allowance_for(source, CAPTURE_SOURCE_TIMEOUT_SECONDS) == 610


def generic_source(**fields: Any) -> dict[str, Any]:
    return {"name": "Generic", "url": "https://generic.test", "active": True, "language": "en", **fields}


@pytest.mark.parametrize("value", [12, 0, 16, "12", "", None])
@pytest.mark.parametrize("family", [{}, {"contract_family": "generic"}, {"contract_family": "exact-book-list"}])
def test_a_source_that_is_not_a_ranking_table_may_not_declare_it(family: dict[str, str], value: Any) -> None:
    """Without this refusal the incomplete route raises in the stage budget of every source."""
    assert validate_config({"sources": [generic_source(**family)]}) == []
    (error,) = [
        error
        for error in validate_config({"sources": [generic_source(**family, **{FIELD: value})]})
        if "requires the ranking-table contract" in error
    ]
    assert FIELD in error


def test_a_legacy_table_without_rows_needs_a_complete_route() -> None:
    legacy = generic_source(
        metadata_ranking_table=True,
        expected_table_headers=["Rank", "Title"],
        expected_visible_markers=["Bestsellers"],
    )
    assert validate_config({"sources": [legacy]}) == []
    (error,) = validate_config({"sources": [{**legacy, FIELD: 12}]})
    assert "ranking detail route is missing: ranking_detail_link_selector" in error


# --- Budgets ------------------------------------------------------------------


def test_a_source_that_declares_nothing_keeps_its_allowance_and_stage_budget() -> None:
    source = undeclared_source()
    assert capture_source_allowance_for(source, CAPTURE_SOURCE_TIMEOUT_SECONDS) == 10 + 24 * 3
    assert capture_source_allowance_for(source, CAPTURE_SOURCE_RETRY_TIMEOUT_SECONDS) == 30 + 24 * 3
    assert capture_runtime_budget_for([source, single_page_source()]) == CAPTURE_RUNTIME_BUDGET_SECONDS + 24 * 3


def test_a_declared_allowance_grows_the_source_and_its_retry() -> None:
    source = slow_source()
    assert capture_source_allowance_for(source, CAPTURE_SOURCE_TIMEOUT_SECONDS) == 298
    assert capture_source_allowance_for(source, CAPTURE_SOURCE_RETRY_TIMEOUT_SECONDS) == 318


def test_the_stage_budget_grows_by_the_same_amount_and_only_for_that_source() -> None:
    grown = capture_source_allowance_for(slow_source(), CAPTURE_SOURCE_TIMEOUT_SECONDS) - (
        capture_source_allowance_for(undeclared_source(), CAPTURE_SOURCE_TIMEOUT_SECONDS)
    )
    other = detail_route_source(rows=2, max_pages=100)
    assert grown == 24 * 9
    assert capture_runtime_budget_for([slow_source(), other]) == (
        capture_runtime_budget_for([undeclared_source(), other]) + grown
    )


# --- Capture ------------------------------------------------------------------


def capture_slow_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: dict[str, Any]
) -> tuple[dict[str, Any], list[float]]:
    """Capture one source whose pages cost what Yes24's cost on the run server."""
    clock = FakeClock()
    timeouts: list[float] = []

    def opener(request: Any, timeout: float) -> FakeResponse:
        url = request.full_url
        timeouts.append(timeout)
        tail = url.rsplit("/", 1)[-1]
        cost = PAGE_SECONDS if tail.isdigit() else LIST_SECONDS
        if cost > timeout:
            clock.advance(timeout)
            raise TimeoutError("fake socket timeout")
        clock.advance(cost)
        return FakeResponse(url, detail_html(int(tail)) if tail.isdigit() else list_html(ROWS_READ))

    DoorSeam(monkeypatch).opener(opener)
    result = ProductionCodexCaptureAdapter(clock).prepare(
        write_config(tmp_path, [source]), tmp_path / "run", live=True, effective_date=RUN_DATE
    )
    return run_status(result, source["name"]), timeouts


def test_a_slow_route_that_declares_its_allowance_captures_every_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, timeouts = capture_slow_site(tmp_path, monkeypatch, slow_source())

    assert run["status"] == "codex-captured"
    assert run["duration_seconds"] == pytest.approx(LIST_SECONDS + ROWS_READ * PAGE_SECONDS)
    # One request is still held to the ten-second socket timeout.
    assert timeouts == [CAPTURE_SOURCE_TIMEOUT_SECONDS] * (1 + ROWS_READ)


def test_the_same_route_without_the_declaration_fails_closed_on_both_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _timeouts = capture_slow_site(tmp_path, monkeypatch, undeclared_source())

    assert run["status"] == "failed"
    assert [attempt["reason"] for attempt in run["capture_attempts"]] == [
        "capture per-source bound exhausted after 82.0s",
        "capture per-source bound exhausted after 102.0s",
    ]
    assert list((tmp_path / "run").glob("codex-capture-*.json")) == []


# --- Onboarding ---------------------------------------------------------------

DETAIL_URL = "https://example.test/books/{rank}"
ONBOARDING_METADATA: dict[str, Any] = {
    **{key: value for key, value in RANKING_METADATA.items() if key != "ranking_identifier_selector"},
    "ranking_evidence_url": "detail_page",
    "ranking_detail_link_selector": ".ranking-title",
    "ranking_detail_url_pattern": r"https://example\.test/books/[0-9]+",
    "ranking_detail_scope_selector": ".product-detail",
    "ranking_detail_fields": ["isbn"],
    "ranking_detail_identifier_pattern": r"ISBN:\s*(?P<identifier>97[89][0-9]{10})",
    "ranking_detail_max_pages": MAX_PAGES,
}
OPERATOR_METADATA = {**ONBOARDING_METADATA, FIELD: 12}


def detail_evidence() -> dict[str, Any]:
    """Accepted probe evidence. Its declarations do not hold the allowance: the probe has no option for it."""
    rows = "".join(
        f'<div class="ranking-row"><a class="ranking-title" href="{DETAIL_URL.format(rank=rank)}">'
        f'Ranking Book {rank}</a><span class="ranking-author">Ranking Author {rank}</span></div>'
        for rank in range(1, 21)
    )
    return {
        **_ranking_evidence(),
        "html": (
            f"<html><body><h1>{RANKING_HEADING}</h1>{rows}"
            f"<p>Nonfiction ranking: {RANKING_METADATA['ranking_source_statement']}</p></body></html>"
        ),
        "contract_metadata": dict(ONBOARDING_METADATA),
        "detail_pages": [
            {
                **dict.fromkeys(("source_page", "detail_url", "resolved_url"), DETAIL_URL.format(rank=rank)),
                "html": f'<div class="product-detail">ISBN: {_ranking_isbn(rank)}</div>',
            }
            for rank in range(1, 21)
        ],
    }


def test_the_scaffold_writes_the_declaration_into_the_resolved_configuration(tmp_path: Path) -> None:
    helper = _ranking_helper_metadata()
    for rank, entry in enumerate(helper["entries"], start=1):
        entry["evidence_url"] = DETAIL_URL.format(rank=rank)
    paths = _ready_case(
        tmp_path,
        fixture_sort_label="",
        metadata=OPERATOR_METADATA,
        evidence=detail_evidence(),
        helper_metadata=helper,
    )
    report, code = _call(paths, metadata=OPERATOR_METADATA)

    assert (code, report["status"]) == (0, "created"), report
    for key in ("pilot_config", "pilot_live_config", "live_config"):
        raw = json.loads(paths[key].read_text(encoding="utf-8"))
        source = resolve_weekly_portfolio(raw, paths[key])["sources"][-1]
        assert (source["name"], source[FIELD]) == (RANKING_METADATA["source_name"], 12)
        assert capture_source_allowance_for(source, CAPTURE_SOURCE_TIMEOUT_SECONDS) == 298
    # The replay fixture keeps the declaration with the rest of the contract.
    page = json.loads(paths["page_fixture_path"].read_text(encoding="utf-8"))
    assert page["contract_metadata"][FIELD] == 12


@pytest.mark.parametrize(
    "value, expected",
    [(3, "above 3"), (16, "must not exceed 15"), (True, "must be an integer"), ("12", "must be an integer")],
)
def test_the_scaffold_refuses_an_invalid_declaration(value: Any, expected: str) -> None:
    with pytest.raises(ScaffoldError, match=expected):
        normalize_operator_metadata({**ONBOARDING_METADATA, FIELD: value})


@pytest.mark.parametrize("value, expected", [(12, "route is missing"), (0, "route is missing"), (None, "integer")])
def test_the_scaffold_refuses_the_declaration_without_a_route(value: Any, expected: str) -> None:
    with pytest.raises(ScaffoldError, match=expected):
        normalize_operator_metadata({**RANKING_METADATA, FIELD: value})


def test_the_scaffold_refuses_the_declaration_on_another_contract_and_above_the_route_limit() -> None:
    with pytest.raises(ScaffoldError, match="requires the ranking-table contract"):
        normalize_operator_metadata({**GENERIC_METADATA, FIELD: 12})
    with pytest.raises(ScaffoldError, match="must not exceed 600"):
        normalize_operator_metadata({**ONBOARDING_METADATA, "ranking_detail_max_pages": 41, FIELD: 15})


PREVIEW_OPTION = "--ranking-detail-page-allowance-seconds"


def detail_preview_case(tmp_path: Path, max_pages: int) -> dict[str, Any]:
    """The confirmed ranking case with a detail route in its retained evidence, not the allowance."""
    case = _ranking_case(tmp_path)
    evidence = json.loads(case["evidence"].read_text(encoding="utf-8"))
    page = "https://www.publishnews.com.br/livro/{rank}"
    parts = evidence["html"].split('<div class="pn-ranking-livro">')
    for rank in range(1, len(parts)):
        parts[rank] = f'<a class="pn-link" href="{page.format(rank=rank)}">livro</a>{parts[rank]}'
    evidence["html"] = '<div class="pn-ranking-livro">'.join(parts)
    evidence["contract_metadata"] = {
        **{key: value for key, value in PREVIEW_RANKING_METADATA.items() if key != "ranking_identifier_selector"},
        "ranking_evidence_url": "detail_page",
        "ranking_detail_link_selector": ".pn-link",
        "ranking_detail_url_pattern": r"https://www\.publishnews\.com\.br/livro/[0-9]+",
        "ranking_detail_scope_selector": ".produto",
        "ranking_detail_fields": ["isbn"],
        "ranking_detail_identifier_pattern": r"ISBN:\s*(?P<identifier>97[89][0-9]{10})",
        "ranking_detail_max_pages": max_pages,
    }
    evidence["detail_pages"] = [
        {
            **dict.fromkeys(("source_page", "detail_url", "resolved_url"), page.format(rank=rank)),
            "html": f'<div class="produto">ISBN: {_isbn(rank)}</div>',
        }
        for rank in range(2, len(parts))  # the first row is excluded by its title
    ]
    case["evidence"].write_text(json.dumps(evidence), encoding="utf-8")
    helper_path = case["repo"] / "helper.json"
    helper = json.loads(helper_path.read_text(encoding="utf-8"))
    for rank, entry in enumerate(helper["entries"], start=2):
        entry["evidence_url"] = page.format(rank=rank)
    helper_path.write_text(json.dumps(helper), encoding="utf-8")
    identifier = case["args"].index("--ranking-identifier-selector")
    del case["args"][identifier : identifier + 2]
    case["args"] += ["--ranking-evidence-url", "detail_page"]
    return case


@pytest.mark.parametrize("max_pages, value", [(24, 12), (40, 15)])
def test_add_source_previews_a_valid_allowance(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, max_pages: int, value: int
) -> None:
    case = detail_preview_case(tmp_path, max_pages)
    assert main([*case["args"], PREVIEW_OPTION, str(value)]) == 3
    report = json.loads(capsys.readouterr().out)
    assert report["confirmation_token"]
    assert report["onboarding_request"]["metadata"][FIELD] == value


@pytest.mark.parametrize(
    "max_pages, value, expected",
    [(24, 16, "must not exceed 15"), (24, 3, "above 3"), (41, 15, "must not exceed 600")],
)
def test_add_source_gives_no_token_for_an_allowance_the_confirmed_run_refuses(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, max_pages: int, value: int, expected: str
) -> None:
    case = detail_preview_case(tmp_path, max_pages)
    before = _snapshot_tree(case["repo"])
    assert main([*case["args"], PREVIEW_OPTION, str(value)]) == 1
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["reason_code"] == "metadata_invalid"
    assert expected in output
    assert not report.get("confirmation_token")
    assert _snapshot_tree(case["repo"]) == before


def test_add_source_gives_no_token_for_an_allowance_on_another_contract(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    paths = _base_repo(tmp_path)
    _init_git(paths["repo"])
    before = _snapshot_tree(paths["repo"])
    assert main([*_args(paths), PREVIEW_OPTION, "12"]) == 1
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["reason_code"] == "metadata_invalid"
    assert f"{FIELD} requires the ranking-table contract" in output
    assert not report.get("confirmation_token")
    assert _snapshot_tree(paths["repo"]) == before


def test_add_source_and_scaffold_take_the_declaration_as_an_option() -> None:
    parser = argparse.ArgumentParser()
    onboarding.add_ranking_table_arguments(parser)
    assert getattr(parser.parse_args(["--ranking-detail-page-allowance-seconds", "12"]), FIELD) == 12
    assert getattr(parser.parse_args([]), FIELD) is None


def test_add_source_keeps_an_option_the_probe_evidence_does_not_hold() -> None:
    evidence = detail_evidence()
    verdict = evaluate_source_feasibility({**ONBOARDING_METADATA, "url": SOURCE_URL}, evidence)
    assert verdict.accepted, verdict.reason
    assert build_metadata(OPERATOR_METADATA, evidence, verdict)[FIELD] == 12

    # Retained evidence that does hold it must agree with the option.
    evidence["contract_metadata"][FIELD] = 12
    without_option = {key: value for key, value in OPERATOR_METADATA.items() if key != FIELD}
    assert build_metadata(without_option, evidence, verdict)[FIELD] == 12
    with pytest.raises(SourceOnboardingError, match=f"{FIELD} does not match"):
        build_metadata({**OPERATOR_METADATA, FIELD: 11}, evidence, verdict)


def test_the_probe_has_no_option_and_refuses_an_invalid_declaration_before_any_request(
    door_seam: DoorSeam, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert RANKING_FIELD_SPECS_BY_NAME[FIELD].probe_option == ""

    def no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("an invalid declaration must be refused before any request")

    for declared, expected in (
        ({**ONBOARDING_METADATA, FIELD: 16}, "must not exceed 15"),
        ({**RANKING_METADATA, FIELD: 12}, "ranking detail route is missing"),
    ):
        door_seam.opener(no_network)
        code = probe_source_candidates(
            [SOURCE_URL],
            ["Synthetic"],
            ["bestseller/ranking"],
            contract_families=["ranking-table"],
            contract_metadata=[declared],
            ledger_path=tmp_path / "ledger.json",
            feasibility_dir=tmp_path / "drafts",
        )
        assert code == 2
        assert expected in capsys.readouterr().out

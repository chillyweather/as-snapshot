"""Onboarding an annual source with its edition declaration (Issue #1293).

The source contract battery requires every annual source to declare an
``annual_edition`` object (Issue #680). ``add-source`` takes it as one JSON
object, previews it, and writes it verbatim into the new portfolio entry.

The retained page is the trimmed Shinsho Taisho 2026 fixture of Issue #1279.
No test here makes a network request.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from source_contract_battery import assert_source_onboarding_metadata
from state_store_support import seed_state
from state_store_support import state_snapshot
from test_issue_339_source_onboarding import _args as _weekly_list_args
from test_issue_339_source_onboarding import _base_repo as _weekly_list_repo
from test_issue_339_source_onboarding import _init_git as _init_weekly_list_git

from autoscout.__main__ import main
from autoscout.config import load_validated_config
from autoscout.replay_fixtures import build_replay_fixture_pair
from autoscout.source_onboarding import OnboardingRunners
from autoscout.source_onboarding_transaction import default_replay_runner
from autoscout.source_proposals import normalize_source_identity
from autoscout.source_scaffold import ScaffoldError
from autoscout.source_scaffold import build_probation_replay_contract_metadata
from autoscout.source_scaffold import normalize_operator_metadata
from autoscout.source_scaffold import run_scaffold_probation_source

FIXTURE = Path(__file__).parent / "fixtures" / "issue-1279-shinsho-taisho-page.html"
URL = "https://www.chuko.co.jp/all-label/chuokoron/shinsho_award/"
SOURCE_NAME = "Shinsho Taisho"
RUN_DATE = "2026-11-29"
# The page's headings are images, so its first heading with text is the
# winner's title, set in the first row.
HEADING = "カウンセリングとは何か"
DECLARATION: dict[str, Any] = {
    "contract_family": "award-list",
    "award_year": 2026,
    "award_year_phrase": "新書大賞{year}",
    "award_rows_container": ".award-area",
    "award_row_selector": ".detail",
    "award_row_fields": {"title": "h4", "author": "h5, .name"},
    "award_expected_row_count": 20,
}
ANNUAL_EDITION: dict[str, Any] = {
    "edition_year": 2026,
    "landing_url": URL,
    "release_window": {"opens": "02-01", "closes": "03-31"},
    "stages": ["list"],
    "tracked_stage": "list",
}
ROWS = (
    ("カウンセリングとは何か", "東畑開人"),
    ("ユダヤ人の歴史", "鶴見太郎"),
    ("福音派", "加藤喜之"),
)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=repo, check=False, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


def _repo(tmp_path: Path) -> dict[str, Any]:
    repo = tmp_path / "repo"
    (repo / "configs").mkdir(parents=True)
    (repo / "data" / "current-weekly-pilot").mkdir(parents=True)
    (repo / "runs" / "current-weekly-pilot-russian").mkdir(parents=True)
    seed_state(repo / "runs" / "current-weekly-pilot-russian")
    (repo / "docs").mkdir()
    portfolio = repo / "configs" / "current-weekly-portfolio.json"
    _write_json(portfolio, {"sources": [{"name": "Existing", "url": "https://existing.test", "language": "en"}]})
    configs: list[Path] = []
    for filename in ("current-weekly-pilot.json", "current-weekly-pilot-live.json", "current-weekly-live.json"):
        config = repo / "configs" / filename
        configs.append(config)
        _write_json(
            config, {"run_date": RUN_DATE, "weekly_portfolio": portfolio.name, "sources": [{"name": "Existing"}]}
        )
    evidence = repo / "data" / "source-candidate-captures" / "shinsho-taisho-retained.json"
    _write_json(
        evidence,
        {
            "collection_mode": "source-candidate-probe",
            "source_url": URL,
            "source_page": URL,
            "resolved_url": URL,
            "head_status": 200,
            "get_status": 200,
            "reference_date": RUN_DATE,
            "html": FIXTURE.read_text(encoding="utf-8"),
            "contract_family": "award-list",
            "contract_metadata": DECLARATION,
            "source_name": SOURCE_NAME,
            "signal_family": "award",
        },
    )
    helper = repo / "helper.json"
    _write_json(
        helper,
        {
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
                for index, (title, author) in enumerate(ROWS, start=1)
            ],
        },
    )
    feasibility = repo / "feasibility-draft.md"
    feasibility.write_text(
        f"# Issue #1293 feasibility evidence\n\nSource: {SOURCE_NAME}\n\nURL: {URL}\n\n"
        "The retained evidence confirms a bounded annual award list.\n",
        encoding="utf-8",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "initial")
    return {"repo": repo, "portfolio": portfolio, "configs": configs, "evidence": evidence, "helper": helper}


def _args(
    case: dict[str, Any],
    *,
    cadence: tuple[str, str] = ("annual", "annual"),
    annual_edition: Any = ANNUAL_EDITION,
    url_stability: str = "Stable URL: the page is replaced by each new edition.",
) -> list[str]:
    """The add-source arguments; ``cadence`` is the check_frequency and the refresh_cadence."""
    repo = case["repo"]
    check_frequency, refresh_cadence = cadence
    args = [
        "add-source",
        "--url",
        URL,
        "--probe-evidence",
        str(case["evidence"]),
        "--helper-metadata",
        str(case["helper"]),
        "--feasibility-evidence",
        str(repo / "feasibility-draft.md"),
        "--feasibility-doc",
        str(repo / "docs" / "issue-1293-shinsho-taisho-source-feasibility.md"),
        "--onboarding-issue",
        "1293",
        "--run-date",
        RUN_DATE,
        "--reason",
        "The Shinsho Taisho list is a bounded annual nonfiction award signal.",
        "--source-name",
        SOURCE_NAME,
        "--family",
        "award",
        "--signal-family",
        "award",
        "--access-status",
        "open",
        "--check-frequency",
        check_frequency,
        "--language",
        "ja",
        "--country",
        "Japan",
        "--market",
        "Japan",
        "--expected-category",
        "adult nonfiction",
        "--refresh-cadence",
        refresh_cadence,
        "--url-stability",
        url_stability,
        "--extraction-notes",
        "Metadata-only titles and authors of the twenty ranked shinsho.",
        "--expected-page-heading",
        HEADING,
        "--expected-signal-strength",
        "award winner",
        "--eligible-candidate-category",
        "adult nonfiction",
        "--lifecycle-note",
        "Issue #1293 active and reversible during probation.",
        "--notes",
        "Issue #1293 accepted Source Proposal; replay-first onboarding.",
        "--contract-family",
        "award-list",
        "--award-year",
        "2026",
        "--award-year-phrase",
        DECLARATION["award_year_phrase"],
        "--award-rows-container",
        DECLARATION["award_rows_container"],
        "--award-row-selector",
        DECLARATION["award_row_selector"],
        "--award-row-fields",
        json.dumps(DECLARATION["award_row_fields"], ensure_ascii=False),
        "--award-expected-row-count",
        "20",
        "--proposals-file",
        str(repo / "runs" / "current-weekly-pilot-russian" / "source-proposals.json"),
        "--portfolio-config",
        str(case["portfolio"]),
        "--pilot-config",
        str(case["configs"][0]),
        "--pilot-live-config",
        str(case["configs"][1]),
        "--live-config",
        str(case["configs"][2]),
        "--repo-root",
        str(repo),
    ]
    if annual_edition is not None:
        text = annual_edition if isinstance(annual_edition, str) else json.dumps(annual_edition, ensure_ascii=False)
        args.extend(["--annual-edition", text])
    return args


def _tree(repo: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(repo)): path.read_bytes()
        for path in sorted(repo.rglob("*"))
        if path.is_file() and ".git" not in path.relative_to(repo).parts
    }


def _written(case: dict[str, Any]) -> tuple[dict[str, bytes], dict[str, bytes | None]]:
    """The repository's files and the State Store's content, on either backend."""
    return _tree(case["repo"]), state_snapshot(case["repo"] / "runs" / "current-weekly-pilot-russian")


def _preview(capsys: Any, args: list[str]) -> tuple[int, dict[str, Any]]:
    code = main(args)
    return code, json.loads(capsys.readouterr().out)


def _battery_on_the_staged_portfolio(stage_root: Path, paths: dict[str, Any], source: dict[str, Any]) -> dict[str, Any]:
    """The confirmed run's contract stage, reduced to the onboarding-metadata battery of the new entry."""
    del stage_root
    portfolio = json.loads(paths["config_paths"].portfolio.read_text(encoding="utf-8"))
    entry = next(item for item in portfolio["sources"] if item["name"] == source["name"])
    assert_source_onboarding_metadata(entry)
    return {"status": "passed"}


def test_an_annual_award_list_is_onboarded_with_its_edition_and_passes_the_battery(
    capsys: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    case = _repo(tmp_path)
    code, preview = _preview(capsys, _args(case))
    assert code == 3, preview
    assert preview["onboarding_request"]["metadata"]["annual_edition"] == ANNUAL_EDITION
    runners = OnboardingRunners(
        replay=default_replay_runner,
        contracts=_battery_on_the_staged_portfolio,
        full_suite=lambda *_args, **_kwargs: {"status": "passed"},
    )
    monkeypatch.setattr("autoscout.source_onboarding_transaction.default_onboarding_runners", lambda: runners)

    confirmed = [*_args(case), "--confirmation-token", preview["confirmation_token"], "--confirmed-by-editor"]
    assert main(confirmed) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["outcome"] == "completed", report
    assert next(stage for stage in report["stages"] if stage["stage"] == "contracts")["outcome"] == "passed"

    source = json.loads(case["portfolio"].read_text(encoding="utf-8"))["sources"][-1]
    assert source["name"] == SOURCE_NAME
    assert source["annual_edition"] == ANNUAL_EDITION
    assert {field: source[field] for field in DECLARATION} == DECLARATION
    assert_source_onboarding_metadata(source)
    source_run = next(stage for stage in report["stages"] if stage["stage"] == "replay")["source_run"]
    assert source_run["status"] == "collected"
    for config in case["configs"]:
        load_validated_config(config)
    # The edition belongs to the portfolio entry alone, not to the replay pair.
    fixtures = sorted((case["repo"] / "data" / "current-weekly-pilot").glob("*.json"))
    assert fixtures
    for fixture in fixtures:
        assert "annual_edition" not in fixture.read_text(encoding="utf-8"), fixture.name


@pytest.mark.parametrize(
    ("arguments", "reason_code", "next_action_code", "message"),
    [
        ({"annual_edition": None}, "annual_edition_required", "declare_annual_edition", "requires an annual_edition"),
        (
            {"annual_edition": {key: value for key, value in ANNUAL_EDITION.items() if key != "tracked_stage"}},
            "annual_edition_invalid",
            "correct_annual_edition",
            "annual_edition is missing: tracked_stage",
        ),
        (
            {"annual_edition": {**ANNUAL_EDITION, "release_window": {"opens": "2026-02-01", "closes": "03-31"}}},
            "annual_edition_invalid",
            "correct_annual_edition",
            "release_window.opens must be MM-DD text",
        ),
        (
            {"annual_edition": {**ANNUAL_EDITION, "edition_year": 2025}},
            "annual_edition_invalid",
            "correct_annual_edition",
            "edition_year 2025 disagrees with award_year 2026",
        ),
        # The scaffold refuses an award list that is not annual, so the
        # preview asks for the annual cadence and not for dropping the edition.
        (
            {"cadence": ("weekly", "weekly")},
            "award_list_not_annual",
            "declare_award_list_annual",
            "award-list requires an annual check_frequency or refresh_cadence",
        ),
        (
            {"cadence": ("weekly", "weekly"), "annual_edition": None},
            "award_list_not_annual",
            "declare_award_list_annual",
            "award-list requires an annual check_frequency or refresh_cadence",
        ),
        # The contract battery requires the exact spelling, and config load
        # requires the two fields to agree, so the preview refuses both.
        (
            {"cadence": ("Annual", "Annual")},
            "annual_cadence_invalid",
            "correct_annual_cadence",
            "refresh_cadence exactly 'annual'",
        ),
        (
            {"cadence": ("annual", "weekly")},
            "annual_cadence_invalid",
            "correct_annual_cadence",
            "'refresh_cadence' must equal 'check_frequency'",
        ),
        (
            {"cadence": ("weekly", "annual")},
            "annual_cadence_invalid",
            "correct_annual_cadence",
            "'refresh_cadence' must equal 'check_frequency'",
        ),
        (
            {"url_stability": "Permanent page that carries each edition."},
            "annual_url_stability_invalid",
            "correct_url_stability",
            "url_stability must begin with 'stable' or 'year-specific'",
        ),
    ],
    ids=[
        "annual-without-edition",
        "missing-key",
        "malformed-window",
        "edition-year-disagrees",
        "award-list-not-annual",
        "award-list-not-annual-without-edition",
        "capitalised-annual",
        "annual-check-weekly-refresh",
        "weekly-check-annual-refresh",
        "unsupported-url-stability",
    ],
)
def test_the_preview_refuses_an_unusable_edition_declaration_and_writes_nothing(
    capsys: Any,
    tmp_path: Path,
    arguments: dict[str, Any],
    reason_code: str,
    next_action_code: str,
    message: str,
) -> None:
    case = _repo(tmp_path)
    before = _written(case)

    code, report = _preview(capsys, _args(case, **arguments))

    assert code not in (0, 3), report
    assert report["stage"] == "proposal"
    assert report["reason_code"] == reason_code
    assert report["next_action_code"] == next_action_code
    assert report["next_action"].strip()
    assert message in report["reason"]
    assert "confirmation_token" not in report
    assert _written(case) == before
    assert _git(case["repo"], "status", "--porcelain") == ""


def test_a_non_object_edition_is_refused_by_the_cli(capsys: Any, tmp_path: Path) -> None:
    case = _repo(tmp_path)
    before = _written(case)

    with pytest.raises(SystemExit) as refused:
        main(_args(case, annual_edition='["list"]'))

    assert refused.value.code == 2
    assert "expected a JSON object" in capsys.readouterr().err
    assert _written(case) == before


def test_the_confirmation_token_covers_the_edition_declaration(capsys: Any, tmp_path: Path) -> None:
    case = _repo(tmp_path)
    changed = {**ANNUAL_EDITION, "release_window": {"opens": "02-01", "closes": "04-30"}}
    _code, first = _preview(capsys, _args(case))
    _code, second = _preview(capsys, _args(case, annual_edition=changed))
    first_request, second_request = first["onboarding_request"], second["onboarding_request"]
    assert first_request["metadata"].pop("annual_edition") == ANNUAL_EDITION
    assert second_request["metadata"].pop("annual_edition") == changed
    assert first_request == second_request

    assert first["confirmation_token"] != second["confirmation_token"]

    # The token of one edition does not confirm another, and the refusal writes nothing.
    before = _written(case)
    code, refused = _preview(
        capsys,
        [
            *_args(case, annual_edition=changed),
            "--confirmation-token",
            first["confirmation_token"],
            "--confirmed-by-editor",
        ],
    )
    assert code not in (0, 3)
    assert refused["reason_code"] == "confirmation_payload_mismatch"
    assert _written(case) == before


# The previewed metadata of a weekly exact list, as it was before Issue #1293:
# a source that is not annual gains no key from the edition declaration.
WEEKLY_LIST_METADATA_KEYS = {
    "access_status",
    "check_frequency",
    "country",
    "eligible_candidate_category",
    "expected_category",
    "expected_page_heading",
    "expected_signal_strength",
    "expected_sort_label",
    "extraction_notes",
    "family",
    "language",
    "lifecycle_note",
    "market",
    "notes",
    "refresh_cadence",
    "signal_family",
    "source_name",
    "url",
    "url_stability",
}


def test_a_source_that_is_not_annual_previews_the_payload_it_did_before(capsys: Any, tmp_path: Path) -> None:
    paths = _weekly_list_repo(tmp_path)
    _init_weekly_list_git(paths["repo"])

    code, preview = _preview(capsys, _weekly_list_args(paths))

    assert code == 3, preview
    assert set(preview["onboarding_request"]["metadata"]) == WEEKLY_LIST_METADATA_KEYS


def test_the_edition_on_a_source_that_is_not_annual_is_refused(capsys: Any, tmp_path: Path) -> None:
    paths = _weekly_list_repo(tmp_path)
    _init_weekly_list_git(paths["repo"])
    state_dir = paths["repo"] / "runs" / "current-weekly-pilot-russian"
    before = (_tree(paths["repo"]), state_snapshot(state_dir))

    code, report = _preview(capsys, [*_weekly_list_args(paths), "--annual-edition", json.dumps(ANNUAL_EDITION)])

    assert code not in (0, 3), report
    assert report["reason_code"] == "annual_edition_not_annual"
    assert report["next_action_code"] == "remove_annual_edition"
    assert "confirmation_token" not in report
    assert (_tree(paths["repo"]), state_snapshot(state_dir)) == before


def _scaffold_metadata() -> dict[str, Any]:
    return {
        "source_name": SOURCE_NAME,
        "url": URL,
        "family": "award",
        "access_status": "open",
        "check_frequency": "annual",
        "language": "ja",
        "country": "Japan",
        "market": "Japan",
        "expected_category": "adult nonfiction",
        "signal_family": "award",
        "refresh_cadence": "annual",
        "url_stability": "Stable URL: the page is replaced by each new edition.",
        "extraction_notes": "Metadata-only titles and authors of the twenty ranked shinsho.",
        "expected_page_heading": HEADING,
        "expected_signal_strength": "award winner",
        "eligible_candidate_category": "adult nonfiction",
        "lifecycle_note": "Issue #1293 active and reversible during probation.",
        "notes": "Issue #1293 accepted Source Proposal; replay-first onboarding.",
        **DECLARATION,
    }


def test_the_scaffold_add_source_calls_keeps_the_edition_out_of_the_replay_pair(tmp_path: Path) -> None:
    """The confirmed add-source run builds its replay pair and scaffolds as here, from metadata with the edition."""
    case = _repo(tmp_path)
    repo = case["repo"]
    evidence = json.loads(case["evidence"].read_text(encoding="utf-8"))
    with_edition = normalize_operator_metadata({**_scaffold_metadata(), "annual_edition": ANNUAL_EDITION})
    without_edition = normalize_operator_metadata(_scaffold_metadata())
    assert with_edition["annual_edition"] == ANNUAL_EDITION
    replay_metadata = build_probation_replay_contract_metadata(with_edition)
    assert replay_metadata == build_probation_replay_contract_metadata(without_edition)
    pair = build_replay_fixture_pair(
        URL,
        "shinsho-taisho",
        evidence,
        source_name=SOURCE_NAME,
        signal_family="award",
        contract_family="award-list",
        contract_metadata=replay_metadata,
        signal_strength="award winner",
        candidate_category="adult nonfiction",
        language="ja",
        helper_metadata_file=case["helper"],
    )
    assert b"annual_edition" not in pair.page_bytes + pair.extraction_bytes
    page_fixture = repo / "data" / "current-weekly-pilot" / "shinsho-taisho-page.json"
    extraction_fixture = repo / "data" / "current-weekly-pilot" / "shinsho-taisho-extraction.json"
    page_fixture.write_bytes(pair.page_bytes)
    extraction_fixture.write_bytes(pair.extraction_bytes)
    proposal_file = repo / "accepted-proposals.json"
    _write_json(
        proposal_file,
        [
            {
                "id": "proposal-1293-shinsho",
                "source_url": URL,
                "normalized_source": normalize_source_identity(URL),
                "source_name": SOURCE_NAME,
                "status": "accepted",
            }
        ],
    )

    report, code = run_scaffold_probation_source(
        probe_evidence=case["evidence"],
        page_fixture=page_fixture,
        extraction_fixture=extraction_fixture,
        helper_metadata_file=case["helper"],
        proposal_file=proposal_file,
        proposal_id="proposal-1293-shinsho",
        slug="shinsho-taisho",
        portfolio_config=case["portfolio"],
        pilot_config=case["configs"][0],
        pilot_live_config=case["configs"][1],
        live_config=case["configs"][2],
        metadata=with_edition,
    )

    assert code == 0, report
    source = json.loads(case["portfolio"].read_text(encoding="utf-8"))["sources"][-1]
    assert source["annual_edition"] == ANNUAL_EDITION
    assert_source_onboarding_metadata(source)


@pytest.mark.parametrize(
    ("cadence", "message"),
    [
        (("Annual", "Annual"), "refresh_cadence exactly 'annual'"),
        (("annual", "weekly"), "'refresh_cadence' must equal 'check_frequency'"),
        (("weekly", "annual"), "'refresh_cadence' must equal 'check_frequency'"),
    ],
    ids=["capitalised-annual", "annual-check-weekly-refresh", "weekly-check-annual-refresh"],
)
def test_the_scaffold_refuses_the_annual_cadence_the_preview_refuses(cadence: tuple[str, str], message: str) -> None:
    check_frequency, refresh_cadence = cadence
    metadata = {
        **_scaffold_metadata(),
        "check_frequency": check_frequency,
        "refresh_cadence": refresh_cadence,
        "annual_edition": ANNUAL_EDITION,
    }

    with pytest.raises(ScaffoldError, match=re.escape(message)):
        normalize_operator_metadata(metadata)

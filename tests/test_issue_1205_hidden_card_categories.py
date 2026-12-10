"""Stored cards of the categories a source no longer collects leave the review (#1205)."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest
from state_store_support import read_state
from state_store_support import seed_state
from state_store_support import state_snapshot
from test_issue_1025_rules_on_history import _add_cookbook_rule
from test_issue_1025_rules_on_history import _config
from test_issue_1025_rules_on_history import _record
from test_issue_1025_rules_on_history import _render
from test_issue_1025_rules_on_history import _retired
from test_issue_1025_rules_on_history import _source
from test_issue_1025_rules_on_history import _state
from test_issue_1025_rules_on_history import _withheld
from test_issue_1025_rules_on_history import _write

from autoscout.config import resolve_weekly_portfolio_or_raise
from autoscout.config import validate_config
from autoscout.hidden_card_categories import category_hides
from autoscout.review_rendering import render_review

ROOT = Path(__file__).resolve().parents[1]
PRIZE = "Critics Prize"
OTHER = "Other Prize"
CATEGORIES = ["Fiction", "Poetry", "Translation", "First Book Prize"]


def _card(key: str, category: str = "Poetry", sources: list[str] | None = None, **fields: Any) -> dict[str, Any]:
    title, author = key.split("|")
    return _record(key, title.title(), author.title(), sources or [PRIZE], candidate_category=category, **fields)


def _prize(**fields: Any) -> dict[str, Any]:
    return _source(PRIZE, hidden_card_categories=CATEGORIES, **fields)


def _shown(tmp_path: Path, *cards: dict[str, Any], prize: dict[str, Any] | None = None) -> tuple[set[str], Path]:
    state = _state(tmp_path, list(cards))
    return _render(state, _config(tmp_path, prize or _prize(), _source(OTHER))), state


@pytest.mark.parametrize("category", CATEGORIES)
def test_a_card_of_each_declared_category_is_withheld(tmp_path: Path, category: str) -> None:
    shown, state = _shown(tmp_path, _card("poems|pia poet", category), _card("facts|fay fact", "Nonfiction"))

    assert shown == {"facts|fay fact"}
    (record,) = _withheld(state).values()
    assert (record["hidden_by"], record["category"], record["source_name"]) == ("source_category", category, PRIZE)
    review = (state / "weekly-review.md").read_text(encoding="utf-8")
    expected = (
        "правилами редактора — 0, из отключённых источников — 0, из рубрик, которые источник больше не собирает — 1"
    )
    assert f"**Скрыто из всего обзора**: {expected}." in review
    assert f"Скрыто из всего обзора: {expected}." in (state / "weekly-review.html").read_text(encoding="utf-8")


@pytest.mark.parametrize("category", ["", "poetry", "Poetry Prize", "adult nonfiction"])
def test_another_stored_category_stays(tmp_path: Path, category: str) -> None:
    shown, _state_dir = _shown(tmp_path, _card("poems|pia poet", category))

    assert shown == {"poems|pia poet"}


@pytest.mark.parametrize(
    "fields",
    [
        {"sources": [PRIZE, OTHER]},
        {"sources": [OTHER]},
        {"earlier_source_names": [OTHER]},
    ],
)
def test_a_book_another_source_reported_now_or_earlier_stays(tmp_path: Path, fields: dict[str, Any]) -> None:
    shown, _state_dir = _shown(tmp_path, _card("poems|pia poet", **fields))

    assert shown == {"poems|pia poet"}


@pytest.mark.parametrize("second", [PRIZE, OTHER])
def test_a_current_candidate_counts_the_sources_its_history_knows(tmp_path: Path, second: str) -> None:
    record = _card("poems|pia poet", sources=[second])
    state = _state(tmp_path, [record])
    _write(state / "scouting-candidates.json", [{**_card("poems|pia poet"), "update_delta": "new"}])

    assert _render(state, _config(tmp_path, _prize())) == (set() if second == PRIZE else {"poems|pia poet"})


def test_a_retired_second_source_counts_as_another_source(tmp_path: Path) -> None:
    card = _card("poems|pia poet", sources=[PRIZE, "Retired Catalogue"])
    state = _state(tmp_path, [card])

    assert _render(state, _config(tmp_path, _prize(), _retired())) == {"poems|pia poet"}


def test_a_card_in_work_stays_and_a_settled_one_does_not(tmp_path: Path) -> None:
    statuses = ["", "reject", "already_known", "interested", "maybe_watch", "needs_deeper_analysis"]
    shown, state = _shown(tmp_path, *(_card(f"book {n}|author", editor_status=s) for n, s in enumerate(statuses)))

    assert shown == {"book 3|author", "book 4|author", "book 5|author"}
    assert _withheld(state)["book 1|author"]["editor_status"] == "reject"


def test_a_hard_rule_still_comes_first(tmp_path: Path) -> None:
    state = _state(
        tmp_path, [_card("weeknight|ada cook", content_description="Сборник: простые рецепты на каждый день.")]
    )
    _add_cookbook_rule(state)

    assert _render(state, _config(tmp_path, _prize())) == set()
    assert _withheld(state)["weeknight|ada cook"]["hidden_by"] == "hard_rule"


def test_a_named_exception_stays_and_its_namesakes_do_not(tmp_path: Path) -> None:
    exceptions = [{"title": "Sad Tiger", "author": "Neige Sinno"}]
    shown, _state_dir = _shown(
        tmp_path,
        _card("sad  tiger|neige sinno"),
        _card("sad tiger|someone else"),
        _card("sad tiger two|neige sinno"),
        prize=_prize(hidden_card_exceptions=exceptions),
    )

    assert shown == {"sad  tiger|neige sinno"}


def test_history_is_not_written_and_removing_the_declaration_returns_the_cards(tmp_path: Path) -> None:
    state = _state(tmp_path, [_card("poems|pia poet", editor_status="reject", editor_note="Поэзия.")])
    before = state_snapshot(state)

    assert _render(state, _config(tmp_path, _prize())) == set()
    assert state_snapshot(state) == before
    assert _render(state, _config(tmp_path, _source(PRIZE))) == {"poems|pia poet"}
    assert _withheld(state) == {}
    assert state_snapshot(state) == before


def test_a_card_returns_when_another_source_reports_the_book(tmp_path: Path) -> None:
    shown, state = _shown(tmp_path, _card("poems|pia poet"))
    assert shown == set()

    (record,) = read_state(state, "candidate_history")
    seed_state(
        state, candidate_history=[{**record, "source_evidence": [*record["source_evidence"], {"source_name": OTHER}]}]
    )

    assert _render(state, _config(tmp_path, _prize())) == {"poems|pia poet"}


MALFORMED = [
    {"hidden_card_categories": []},
    {"hidden_card_categories": "Poetry"},
    {"hidden_card_categories": [" "]},
    {"hidden_card_categories": ["Poetry", "Poetry "]},
    {"hidden_card_categories": ["Poetry"], "page_category_allowlist": ["poetry"]},
    {"hidden_card_exceptions": [{"title": "A", "author": "B"}]},
    {"hidden_card_categories": ["Poetry"], "hidden_card_exceptions": []},
    {"hidden_card_categories": ["Poetry"], "hidden_card_exceptions": ["A"]},
    {"hidden_card_categories": ["Poetry"], "hidden_card_exceptions": [{"title": "A"}]},
    {"hidden_card_categories": ["Poetry"], "hidden_card_exceptions": [{"title": "A", "author": ""}]},
    {"hidden_card_categories": ["Poetry"], "hidden_card_exceptions": [{"title": "A", "author": "B", "note": "C"}]},
]


@pytest.mark.parametrize("fields", MALFORMED)
def test_a_malformed_declaration_fails_the_configuration_and_the_render(tmp_path: Path, fields: dict[str, Any]) -> None:
    source = _source(PRIZE, access_status="open", language="en", **fields)
    assert [error for error in validate_config({"sources": [source]}) if "hidden_card" in error]
    buffer = io.StringIO()
    state = _state(tmp_path, [_card("poems|pia poet")])

    with redirect_stdout(buffer):
        assert render_review(state, state, config_path=_config(tmp_path, source)) == 1

    assert "error=review_config_invalid" in buffer.getvalue()


def test_the_nbcc_declaration_names_the_stored_categories_and_the_three_kept_books() -> None:
    path = ROOT / "configs/current-weekly-pilot-live.json"
    resolved = resolve_weekly_portfolio_or_raise(json.loads(path.read_text(encoding="utf-8")), path)
    (hide,) = category_hides(resolved["sources"])

    assert hide.source_name == "National Book Critics Circle Awards"
    assert hide.categories == {"Fiction", "Poetry", "Gregg Barrios Book in Translation", "John Leonard Prize"}
    mood = "Mood Machine: The Rise of Spotify and the Costs of the Perfect Playlist"
    for title, author in (("Ugliness", "Moshtari Hilal"), (mood, "Liz Pelly"), ("Sad Tiger", "Neige Sinno")):
        assert not hide.hides({"title": title, "primary_authors": [author], "candidate_category": "John Leonard Prize"})
    assert hide.hides(
        {"title": "Crown", "primary_authors": ["Evanthia Bromiley"], "candidate_category": "John Leonard Prize"}
    )

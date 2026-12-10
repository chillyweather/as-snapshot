"""Issue #1283: every country a configured source gives the review card has a flag."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from autoscout.html_review import source_flag

PORTFOLIO = Path(__file__).resolve().parents[1] / "configs" / "current-weekly-portfolio.json"


def test_every_configured_source_country_has_a_flag() -> None:
    sources = json.loads(PORTFOLIO.read_text(encoding="utf-8"))["sources"]
    # The rule review_rendering uses for a card's ``source_country``. The row carries the country
    # alone, so a source name or domain mapping cannot hide a missing flag.
    card_countries = {
        str(source.get("name", "")): str(source.get("country", "") or source.get("market", "")) for source in sources
    }
    without_flag = {
        name: country
        for name, country in card_countries.items()
        if country.strip() and source_flag({"source_country": country}) == "🌐"
    }
    assert any(country.strip() for country in card_countries.values())
    assert not without_flag, f"sources whose country has no entry in COUNTRY_FLAGS: {without_flag}"


@pytest.mark.parametrize(
    ("country", "flag"),
    [("Japan", "🇯🇵"), ("South Korea", "🇰🇷"), ("Atlantis", "🌐")],
)
def test_source_flag_for_a_country(country: str, flag: str) -> None:
    assert source_flag({"source_country": country}) == flag

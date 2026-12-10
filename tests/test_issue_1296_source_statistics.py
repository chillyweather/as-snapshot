"""Issue #1296: the source statistics tab of the review page, its counting and its markup."""

from __future__ import annotations

import io
import json
import re
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from state_store_support import seed_state
from test_html_review import _row
from test_html_review import _summary

from autoscout.html_review import COUNTRY_FLAGS
from autoscout.html_review import build_html_review
from autoscout.html_review import source_country_key
from autoscout.html_review import source_flag
from autoscout.review_rendering import render_review
from autoscout.source_statistics import MIN_DECIDED_FOR_RANKING
from autoscout.source_statistics import RECENT_WINDOW_DAYS
from autoscout.source_statistics import build_source_statistics
from autoscout.source_statistics_html import SOURCES_DATA_ID

RUN_DATE = "2026-12-02"
PORTFOLIO = [
    {"name": "Alpha", "active": True, "family": "award", "country": "Spain", "url": "https://alpha.test/list"},
    {"name": "Beta", "active": True, "family": "bestseller/ranking", "country": "USA"},
    {"name": "Gamma", "active": False, "lifecycle_status": "retired", "family": "award"},
]


def book(
    sources: dict[str, str],
    status: str = "",
    first_seen: str = "2026-11-20",
    **extra: Any,
) -> dict[str, Any]:
    """A book reported by each source in *sources* (name -> source_check_date, "" for none)."""
    evidence = [
        {"source_name": name, **({"source_check_date": checked} if checked else {})}
        for name, checked in sources.items()
    ]
    return {"first_seen_date": first_seen, "editor_status": status, "source_evidence": evidence, **extra}


def stats(history: list[dict[str, Any]], run_date: str = RUN_DATE) -> dict[str, Any]:
    return build_source_statistics(history, PORTFOLIO, run_date)


def source(result: dict[str, Any], name: str) -> dict[str, Any]:
    return next(entry for entry in result["sources"] if entry["name"] == name)


# ── Dating ──


def test_a_re_reported_book_stays_in_its_first_seen_month_for_its_source() -> None:
    # A later run replaced the evidence: the check date is the last check, not the first report.
    record = book({"Alpha": "2026-11-28"}, first_seen="2026-09-14")
    result = stats([record])

    assert list(source(result, "Alpha")["months"]) == ["2026-09"]
    assert result["all_months"] == {"2026-09": [0, 0, 0, 1]}
    assert source(result, "Alpha")["last_book"] == "2026-09-14"


def test_every_source_of_a_book_dates_it_by_first_seen() -> None:
    record = book(
        {"Alpha": "2026-09-14", "Beta": "2026-11-03"}, first_seen="2026-09-14", earlier_source_names=["Gamma"]
    )
    result = stats([record])

    for name in ("Alpha", "Beta", "Gamma"):
        assert list(source(result, name)["months"]) == ["2026-09"]


def test_last_book_is_the_latest_first_seen_date_of_the_sources_books() -> None:
    result = stats(
        [book({"Alpha": "2026-11-30"}, first_seen="2026-10-01"), book({"Alpha": ""}, first_seen="2026-11-28")]
    )

    assert source(result, "Alpha")["last_book"] == "2026-11-28"


# ── Archive backfill ──


def test_backfill_counts_in_totals_but_not_in_anything_dated() -> None:
    archived = book({"Alpha": "2026-11-25"}, "interested", first_seen="2026-11-25", archive_backfill={"batch": "x"})
    live = book({"Alpha": "2026-11-25"}, "reject", first_seen="2026-11-25")
    result = stats([archived, live])

    alpha = source(result, "Alpha")
    assert (alpha["books"], alpha["decided"], alpha["useful"]) == (2, 2, 1)
    assert result["overview"]["all"]["books"] == 2
    assert result["backfill_books"] == 1
    assert alpha["months"] == {"2026-11": [0, 0, 1, 0]}
    assert result["all_months"] == {"2026-11": [0, 0, 1, 0]}
    assert result["overview"]["recent"]["books"] == 1
    assert sum(received for received, _useful in alpha["trend"]) == 1


def test_last_book_leaves_out_archive_backfill() -> None:
    archived = {"archive_backfill": {"batch": "x"}}
    result = stats(
        [
            book({"Alpha": ""}, first_seen="2026-11-01"),
            book({"Alpha": ""}, first_seen="2026-11-25", **archived),
            book({"Beta": ""}, "interested", first_seen="2026-11-25", **archived),
        ]
    )

    assert source(result, "Alpha")["last_book"] == "2026-11-01"
    assert source(result, "Beta")["last_book"] == ""
    assert (source(result, "Beta")["books"], source(result, "Beta")["useful"]) == (1, 1)


# ── The run date ──


def test_a_book_first_seen_after_the_run_date_is_left_out_of_everything_dated() -> None:
    later = book({"Alpha": ""}, "interested", first_seen="2026-12-15")
    result = stats([book({"Alpha": ""}, first_seen="2026-12-01"), later])

    alpha = source(result, "Alpha")
    assert result["all_months"] == {"2026-12": [0, 0, 0, 1]}
    assert alpha["months"] == {"2026-12": [0, 0, 0, 1]}
    assert alpha["trend"][-1] == [1, 0]
    assert alpha["last_book"] == "2026-12-01"
    assert result["overview"]["recent"]["books"] == 1
    assert (alpha["books"], alpha["useful"]) == (2, 1)


# ── Several sources ──


def test_a_book_of_several_sources_counts_once_in_totals_and_once_per_source() -> None:
    result = stats([book({"Alpha": "2026-11-20", "Beta": "2026-11-21"}, "maybe_watch")])

    assert result["overview"]["all"]["books"] == 1
    assert result["overview"]["all"]["useful"] == 1
    assert source(result, "Alpha")["useful"] == 1
    assert source(result, "Beta")["useful"] == 1
    assert source(result, "Alpha")["only_here"] == 0
    assert sum(entry["books"] for entry in result["sources"]) == 2


def test_a_book_of_two_sources_of_one_group_counts_once_in_the_group() -> None:
    portfolio = [*PORTFOLIO, {"name": "Delta", "active": True, "family": "award", "country": "Spain"}]
    result = build_source_statistics([book({"Alpha": "", "Delta": ""}, "interested")], portfolio, RUN_DATE)

    award = next(group for group in result["by_family"] if group["key"] == "award")
    assert (award["books"], award["useful"], award["sources"]) == (1, 1, 2)
    spain = next(group for group in result["by_country"] if group["key"] == "Spain")
    assert spain["books"] == 1


def test_country_spellings_fold_into_one_group() -> None:
    result = stats([book({"Beta": ""})])
    result_with_evidence = build_source_statistics(
        [{"first_seen_date": "2026-11-01", "source_evidence": [{"source_name": "Omega", "country": "United States"}]}],
        PORTFOLIO,
        RUN_DATE,
    )

    assert source(result, "Beta")["country"] == "United States"
    assert source(result_with_evidence, "Omega")["country"] == "United States"
    assert source(result_with_evidence, "Omega")["status"] == "unlisted"


def test_a_source_gets_the_country_its_book_card_shows() -> None:
    # Neither the portfolio nor the evidence names a country: the card places the source by its domain.
    evidence = {"source_name": "Audio Charts", "source_url": "https://www.audiobooks.com/browse/nonfiction"}
    result = build_source_statistics(
        [{"first_seen_date": "2026-11-01", "source_evidence": [evidence]}], PORTFOLIO, RUN_DATE
    )
    card_flag = source_flag({"source": "Audio Charts", "source_country": "", "source_url": evidence["source_url"]})

    country = source(result, "Audio Charts")["country"]
    assert country == "Canada"
    assert COUNTRY_FLAGS[country.casefold()] == card_flag


BAD_URL = "https://[bad.example"


def test_a_malformed_portfolio_url_gives_the_source_no_link() -> None:
    portfolio = [{"name": "Broken", "active": True, "url": BAD_URL}]
    result = build_source_statistics([book({"Broken": ""}, "interested")], portfolio, RUN_DATE)

    assert source(result, "Broken")["url"] == ""
    assert source(result, "Broken")["books"] == 1


def test_a_malformed_evidence_url_gives_the_source_no_link() -> None:
    evidence = {"source_name": "Broken", "source_url": BAD_URL}
    result = build_source_statistics(
        [{"first_seen_date": "2026-11-01", "source_evidence": [evidence]}], PORTFOLIO, RUN_DATE
    )

    assert source(result, "Broken")["url"] == ""
    page = build_html_review([_row()], _summary(run_date=RUN_DATE, source_statistics=result))
    assert "[bad.example" not in page.split('id="tab-sources"', 1)[1]


def test_a_card_with_a_malformed_source_url_has_no_country() -> None:
    row = {"source": "Unknown List", "source_country": "", "source_url": BAD_URL}

    assert source_country_key(row["source"], row["source_country"], row["source_url"]) == ""
    assert source_flag(row) == "🌐"


# ── Best and worst ──


def test_only_sources_with_the_minimum_of_decided_books_are_ranked() -> None:
    enough = [book({"Alpha": ""}, "interested")] + [
        book({"Alpha": ""}, "reject") for _ in range(MIN_DECIDED_FOR_RANKING - 1)
    ]
    short = [book({"Beta": ""}, "interested") for _ in range(MIN_DECIDED_FOR_RANKING - 1)]
    result = stats(enough + short)

    assert source(result, "Alpha")["decided"] == MIN_DECIDED_FOR_RANKING
    assert result["best"] == ["Alpha"]
    assert result["worst"] == ["Alpha"]
    assert source(result, "Beta")["ranked"] is False


def test_undecided_books_do_not_reach_the_minimum() -> None:
    result = stats([book({"Alpha": ""}, "interested")] + [book({"Alpha": ""}) for _ in range(MIN_DECIDED_FOR_RANKING)])

    assert result["best"] == []


def test_the_worst_list_ranks_only_sources_still_collected() -> None:
    def decided(name: str, useful: int) -> list[dict[str, Any]]:
        return [book({name: ""}, "interested") for _ in range(useful)] + [
            book({name: ""}, "reject") for _ in range(MIN_DECIDED_FOR_RANKING - useful)
        ]

    portfolio = [*PORTFOLIO, {"name": "Prize", "active": True, "check_frequency": "annual"}]
    history = decided("Alpha", 3) + decided("Gamma", 0) + decided("Omega", 0) + decided("Prize", 1)
    result = build_source_statistics(history, portfolio, RUN_DATE)

    # Gamma is retired and Omega is not in the portfolio: both are left out of the worst list only.
    assert result["worst"] == ["Prize", "Alpha"]
    assert set(result["best"]) == {"Alpha", "Gamma", "Omega", "Prize"}
    assert [source(result, name)["status_mark"] for name in ("Alpha", "Gamma", "Omega", "Prize")] == [
        "",
        "отключён",
        "нет в портфеле",
        "ежегодный",
    ]


def test_the_ranking_lists_mark_a_source_that_is_not_active() -> None:
    history = [book({"Gamma": ""}, "interested") for _ in range(MIN_DECIDED_FOR_RANKING)]
    page = build_html_review([_row()], _summary(run_date=RUN_DATE, source_statistics=stats(history)))

    assert '<span class="st-rank-name">Gamma <span class="st-mark">отключён</span></span>' in page


def test_both_ranking_lists_scale_their_bars_to_one_share() -> None:
    def decided(name: str, useful: int) -> list[dict[str, Any]]:
        return [book({name: ""}, "interested") for _ in range(useful)] + [
            book({name: ""}, "reject") for _ in range(MIN_DECIDED_FOR_RANKING - useful)
        ]

    result = stats(decided("Alpha", 4) + decided("Beta", 1))
    page = build_html_review([_row()], _summary(run_date=RUN_DATE, source_statistics=result))

    # Alpha (40 %) fills its bar; Beta (10 %) takes a quarter of it in both lists.
    assert result["best"] == ["Alpha", "Beta"] and result["worst"] == ["Beta", "Alpha"]
    assert re.findall(r'<span style="width:([\d.]+)%"', page) == ["100.0", "25.0", "25.0", "100.0"]


# ── The 28-day comparison ──


def test_the_two_windows_meet_without_overlap_at_their_boundaries() -> None:
    recent_first = "2026-11-05"  # the run date minus 27 days
    previous_last = "2026-11-04"
    previous_first = "2026-10-08"  # the run date minus 55 days
    before = "2026-10-07"
    history = [
        book({"Alpha": ""}, first_seen=RUN_DATE),
        book({"Alpha": ""}, first_seen=recent_first),
        book({"Alpha": ""}, "reject", first_seen=previous_last),
        book({"Alpha": ""}, "interested", first_seen=previous_first),
        book({"Alpha": ""}, first_seen=before),
        book({"Alpha": ""}, first_seen="2026-12-03"),
    ]
    result = stats(history)

    assert RECENT_WINDOW_DAYS == 28
    assert result["windows"] == {"recent": [recent_first, RUN_DATE], "previous": [previous_first, previous_last]}
    assert result["overview"]["recent"]["books"] == 2
    assert result["overview"]["previous"]["books"] == 2
    assert result["overview"]["previous"]["share"] == 0.5
    assert result["overview"]["all"]["books"] == 6


# ── The rendered tab ──


def _statistics() -> dict[str, Any]:
    history = [book({"Alpha": "2026-11-20"}, "interested") for _ in range(4)] + [
        book({"Alpha": "2026-10-20"}, "reject", first_seen="2026-10-20") for _ in range(8)
    ]
    history.append(book({"Beta </script><b>": "2026-11-21"}, "reject"))
    return build_source_statistics(history, PORTFOLIO, RUN_DATE)


def test_without_statistics_the_page_has_no_sources_tab() -> None:
    page = build_html_review([_row()], _summary())

    assert page == build_html_review([_row()], _summary(source_statistics=None))
    assert 'data-tab="sources"' not in page
    assert SOURCES_DATA_ID not in page
    assert ".st-panel" not in page


def test_with_statistics_the_sources_tab_follows_the_rights_tab() -> None:
    page = build_html_review(
        [_row(), _row(idx=2, identity_key="lead|x", rights_lead_only=True)],
        _summary(run_date=RUN_DATE, source_statistics=_statistics()),
    )

    tabs = re.findall(r'<a class="tab[^"]*" href="#tab-(\w+)"', page)
    assert tabs[-2:] == ["leads", "sources"]
    assert '<section class="tab-panel" id="tab-sources" data-tab="sources">' in page
    assert re.search(r'href="#tab-sources" data-tab="sources">Источники <span class="n">4</span>', page)
    assert '<a href="https://alpha.test/list"' in page
    for heading in ("Где мы сейчас", "Лучшие и худшие источники", "Динамика по месяцам", "Как считали"):
        assert heading in page
    assert "src=" not in page and '<link rel="stylesheet"' not in page


def test_the_embedded_data_cannot_close_its_script() -> None:
    page = build_html_review([_row()], _summary(run_date=RUN_DATE, source_statistics=_statistics()))

    block = re.search(rf'<script type="application/json" id="{SOURCES_DATA_ID}">(.*?)</script>', page, re.S)
    assert block is not None
    assert "<" not in block.group(1)
    data = json.loads(block.group(1))
    assert "Beta </script><b>" in [entry["name"] for entry in data["sources"]]
    # The name is escaped where the markup shows it too.
    assert "Beta &lt;/script&gt;&lt;b&gt;" in page


def _render(tmp_path: Path, sources: list[dict[str, Any]] | None) -> str:
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "scouting-candidates.json").write_text("[]", encoding="utf-8")
    (state / "run-summary.json").write_text(
        json.dumps({"run_date": RUN_DATE, "editor_facing_count": 0}), encoding="utf-8"
    )
    seed_state(state, candidate_history=[{**book({"Alpha": "2026-11-20"}, "interested"), "identity_key": "a|b"}])
    config = None
    if sources is not None:
        config = tmp_path / "config.json"
        config.write_text(json.dumps({"sources": sources}), encoding="utf-8")
    with redirect_stdout(io.StringIO()):
        assert render_review(state, state, config_path=config) == 0
    return (state / "weekly-review.html").read_text(encoding="utf-8")


def test_the_render_adds_the_tab_from_the_configured_portfolio(tmp_path: Path) -> None:
    assert 'id="tab-sources"' in _render(tmp_path / "with", PORTFOLIO)
    assert 'id="tab-sources"' not in _render(tmp_path / "without", None)
    assert 'id="tab-sources"' not in _render(tmp_path / "empty", [])

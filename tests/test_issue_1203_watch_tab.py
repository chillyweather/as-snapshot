"""Issue #1203: the review's tab «Наблюдать» lists the watched books by their return date."""

from __future__ import annotations

import re
from typing import Any

import pytest

from autoscout.html_review import build_html_review
from autoscout.html_review import watch_due_title
from autoscout.review_cards import build_card
from autoscout.review_dates import WATCH_DUE_TOOLTIP
from autoscout.review_dates import is_watch_due
from autoscout.review_dates import watch_order
from autoscout.review_rendering import _markdown_review_table
from autoscout.review_rendering import _render_neutral_row

RUN_DATE = "2026-11-25"


def _row(idx: int, title: str, status: str = "maybe_watch", returns: str = "", **overrides: Any) -> dict[str, Any]:
    row = {
        "idx": idx,
        "identity_key": f"{title.lower()}|author",
        "title": title,
        "authors": "Alex Example",
        "update_delta": "new",
        "priority": "B",
        "signal_count": "1",
        "russian": "",
        "russian_url": "",
        "risk": "no visible risk",
        "risk_comment": "",
        "editor_status": status,
        "editor_note": f"Заметка о {title}." if status else "",
        "editor_return_date": returns,
        "description": "Описание.",
        "first_seen_date": "2026-11-01",
        "source": "Publishers Marketplace",
        "source_url": "https://example.test/deal",
        "links": "",
    }
    row.update(overrides)
    return row


def _summary() -> dict[str, Any]:
    return {
        "run_date": RUN_DATE,
        "delta_counts": {"new": 0, "upgraded": 0, "changed": 0, "unchanged": 0},
        "hidden_by_rule_count": 0,
        "editor_rows_count": 0,
        "total_count": 0,
    }


def _panel(html: str, tab: str) -> str:
    match = re.search(
        rf'<section class="tab-panel" id="tab-{tab}" data-tab="{tab}">(.*?)</section></section>', html, re.S
    )
    assert match, tab
    return match.group(1)


def _titles(panel: str) -> list[str]:
    return re.findall(r'<span class="title">(.*?)</span>', panel)


# ── The order ────────────────────────────────────────────────────────────────


def test_due_books_come_first_then_the_nearest_dates_then_the_undated() -> None:
    rows = [
        _row(1, "Undated"),
        _row(2, "Far", returns="2027-11-24"),
        _row(3, "Due late", returns="2026-11-25"),
        _row(4, "Near", returns="2027-01-31"),
        _row(5, "Due early", returns="2026-10-01"),
        _row(6, "Interested", status="interested"),
        _row(7, "Undecided", status=""),
    ]
    assert [row["title"] for row in watch_order(rows, RUN_DATE)] == ["Due early", "Due late", "Near", "Far", "Undated"]


def test_books_of_one_return_date_keep_the_review_order() -> None:
    rows = [
        _row(1, "Older", returns="2027-01-31", first_seen_date="2026-10-01"),
        _row(2, "Newer", returns="2027-01-31", first_seen_date="2026-11-20"),
    ]
    # The review lists the newest date first.
    assert [row["title"] for row in watch_order(rows, RUN_DATE)] == ["Newer", "Older"]


def test_a_return_date_is_due_on_its_day_and_never_without_a_run_date() -> None:
    assert is_watch_due(_row(1, "A", returns=RUN_DATE), RUN_DATE)
    assert not is_watch_due(_row(1, "A", returns="2026-11-26"), RUN_DATE)
    assert not is_watch_due(_row(1, "A", returns=RUN_DATE), "")
    assert not is_watch_due(_row(1, "A", returns="not a day"), RUN_DATE)


# ── The tab ──────────────────────────────────────────────────────────────────


def _review() -> list[dict[str, Any]]:
    return [
        _row(1, "Due", returns="2026-11-01"),
        _row(2, "Future", returns="2027-01-31"),
        _row(3, "Lead", returns="2026-11-20", rights_lead_only=True),
        _row(4, "Undated"),
        _row(5, "Interested", status="interested"),
        _row(6, "Changed", status="", last_material_change_date="2026-11-24"),
    ]


def test_the_tab_lists_watched_books_and_leads_in_order_and_they_stay_in_their_own_tabs() -> None:
    html = build_html_review(_review(), _summary())

    assert _titles(_panel(html, "watch")) == ["Due", "Lead", "Future", "Undated"]
    assert "Lead" in _titles(_panel(html, "leads"))
    assert {"Due", "Future", "Undated", "Interested"} <= set(_titles(_panel(html, "all")))
    # After «Обновлённые» and before «Сделки и права».
    tabs = re.findall(r'<a class="tab[^"]*" href="#tab-[a-z]+" data-tab="([a-z]+)">', html)
    assert tabs == ["all", "undecided", "updated", "watch", "leads"]


def test_the_tab_link_counts_the_watched_books_and_the_due_ones_in_brackets() -> None:
    html = build_html_review(_review(), _summary())
    assert (
        '<a class="tab" href="#tab-watch" data-tab="watch">'
        'Наблюдать <span class="n" title="Пора вернуться к 2 книгам">4(2)</span></a>'
    ) in html


def test_the_tab_heading_shows_only_the_total() -> None:
    panel = _panel(build_html_review(_review(), _summary()), "watch")
    assert '<h2 class="tab-title">Наблюдать <span class="count">(4)</span></h2>' in panel


@pytest.mark.parametrize(
    ("due", "title"),
    [
        (1, "Пора вернуться к 1 книге"),
        (2, "Пора вернуться к 2 книгам"),
        (5, "Пора вернуться к 5 книгам"),
        (11, "Пора вернуться к 11 книгам"),
        (21, "Пора вернуться к 21 книге"),
        (111, "Пора вернуться к 111 книгам"),
    ],
)
def test_the_due_count_tooltip_takes_the_dative_plural(due: int, title: str) -> None:
    assert watch_due_title(due) == title


def test_without_a_due_book_the_tab_link_shows_only_the_total() -> None:
    html = build_html_review([_row(1, "Future", returns="2027-01-31"), _row(2, "Other", status="")], _summary())
    assert 'data-tab="watch">Наблюдать <span class="n">1</span></a>' in html


def test_the_tab_shows_the_return_date_and_marks_only_the_due_one_by_its_colour() -> None:
    panel = _panel(build_html_review(_review(), _summary()), "watch")

    assert ">Вернуться<" in panel and ">Добавлено<" not in panel
    due = f'<span class="num c-added c-return c-return--due" title="{WATCH_DUE_TOOLTIP}">1 ноября</span>'
    assert due in panel
    assert '<span class="num c-added c-return">31 января 2027</span>' in panel
    assert '<span class="num c-added c-return">—</span>' in panel
    assert panel.count("c-return--due") == 2


def test_the_card_shows_the_return_date_beside_the_note() -> None:
    html = build_html_review([_row(1, "Future", returns="2027-01-31")], _summary())
    assert "<dt>Вернуться к книге</dt><dd>2027-01-31</dd><dt>Заметка редактора</dt>" in html


def test_a_review_without_a_watched_book_has_no_tab_and_no_watch_style() -> None:
    html = build_html_review([_row(1, "Interested", status="interested"), _row(2, "Other", status="")], _summary())
    assert 'data-tab="watch"' not in html
    assert "c-return" not in html


def test_an_updated_watched_book_keeps_the_updated_mark_in_the_tab() -> None:
    row = _row(1, "Changed", returns="2027-01-31", last_material_change_date="2026-11-24")
    panel = _panel(build_html_review([row, _row(2, "Other", status="")], _summary()), "watch")
    assert '<span class="upd">⬆ обновлено 24 ноября</span>' in panel


# ── The review row ───────────────────────────────────────────────────────────


def _review_row(history: dict[str, Any]) -> dict[str, Any]:
    candidate = {"identity_key": "book|author", "title": "Book", "primary_authors": ["Author"]}
    return _render_neutral_row(candidate, {}, {"identity_key": "book|author", **history})


def test_the_review_row_carries_the_date_of_a_watch_decision_only() -> None:
    assert _review_row({"editor_status": "maybe_watch", "editor_return_date": "2027-01-31"})["editor_return_date"] == (
        "2027-01-31"
    )
    # A record whose decision changed without the field removed is not shown a date.
    assert _review_row({"editor_status": "reject", "editor_return_date": "2027-01-31"})["editor_return_date"] == ""
    # An old watch record without the field reads as no date.
    assert _review_row({"editor_status": "maybe_watch", "editor_note": "Подождём."})["editor_return_date"] == ""


# The fields the review adds to a row after the neutral render.
_LATER_FIELDS = {
    "earlier_edition_decisions": [],
    "archive_pending": False,
    "archive_batch_label": "",
    "fit_score": None,
}


def test_the_markdown_review_adds_a_return_column_only_when_a_book_has_a_date() -> None:
    watched = {**_review_row({"editor_status": "maybe_watch", "editor_return_date": "2027-01-31"}), **_LATER_FIELDS}
    old = {**_review_row({"editor_status": "maybe_watch", "editor_note": "Подождём."}), **_LATER_FIELDS}

    header, _delimiter, row = _markdown_review_table([watched], RUN_DATE)[1:4]
    cells = [cell.strip() for cell in header.strip("|").split("|")]
    values = [cell.strip() for cell in row.strip("|").split("|")]
    assert values[cells.index("Вернуться")] == "2027-01-31"
    assert "Вернуться" not in _markdown_review_table([old], RUN_DATE)[1]


def test_the_review_card_carries_the_return_date() -> None:
    assert build_card(_row(1, "Future", returns="2027-01-31"), RUN_DATE)["editor_return_date"] == "2027-01-31"
    assert build_card(_row(1, "Undated"), RUN_DATE)["editor_return_date"] == ""

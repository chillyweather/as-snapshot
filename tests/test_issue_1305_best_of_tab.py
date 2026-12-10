"""Issue #1305: the review tab «Лучшее за <год>» lists the undecided books on the year's best-of lists."""

from __future__ import annotations

import re
from typing import Any

import pytest

from autoscout.best_of_tab import best_of_note
from autoscout.html_review import BEST_OF_SOURCE_WRAP_STYLE
from autoscout.html_review import build_html_review

RUN_DATE = "2026-12-03"
PW = "PW Best Books 2026"
GOODREADS = "Goodreads Choice Awards 2026 Nonfiction"
KIRKUS = "Kirkus Best Nonfiction 2026"


def _list(name: str, year: int = 2026, kind: str = "best-of") -> dict[str, Any]:
    return {"source_name": name, "kind": kind, "year": year}


def _row(idx: int, title: str, lists: list[dict[str, Any]], status: str = "", **overrides: Any) -> dict[str, Any]:
    row = {
        "idx": idx,
        "identity_key": f"{title.lower()}|author",
        "title": title,
        "authors": "Alex Example",
        "update_delta": "unchanged",
        "priority": "B",
        "signal_count": "1",
        "russian": "",
        "russian_url": "",
        "risk": "no visible risk",
        "risk_comment": "",
        "editor_status": status,
        "editor_note": "",
        "description": "Описание.",
        "first_seen_date": "2026-11-01",
        "source": "BookPage Nonfiction",
        "source_url": "https://example.test/list",
        "links": "",
        "year_end_lists": lists,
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


def _tab_links(html: str) -> dict[str, tuple[str, str]]:
    return {
        key: (label, count)
        for key, label, count in re.findall(
            r'<a class="tab[^"]*" href="#tab-[a-z]+" data-tab="([a-z]+)">([^<]+) <span class="n"[^>]*>([^<]+)</span>',
            html,
        )
    }


def _rows() -> list[dict[str, Any]]:
    return [
        _row(1, "One List", [_list(PW)]),
        _row(2, "Unlisted", []),
        _row(3, "Two Lists", [_list(GOODREADS), _list(PW)]),
        _row(4, "Rejected Twice", [_list(GOODREADS), _list(PW)], status="reject"),
        _row(5, "Watched", [_list(PW)], status="maybe_watch"),
        _row(6, "Another One", [_list(GOODREADS)]),
        _row(7, "Anticipated Only", [_list("Most Anticipated 2027", year=2027, kind="anticipated")]),
    ]


# ── The tab and its books ────────────────────────────────────────────────────


def test_the_tab_lists_only_the_undecided_books_on_a_best_of_list() -> None:
    html = build_html_review(_rows(), _summary())

    assert _tab_links(html)["bestof"] == ("Лучшее за 2026", "3")
    panel = _panel(html, "bestof")
    assert '<h2 class="tab-title">Лучшее за 2026 <span class="count">(3)</span></h2>' in panel
    assert set(_titles(panel)) == {"Two Lists", "One List", "Another One"}
    # A decided book never comes back, on however many lists; a watched one is in «Наблюдать».
    assert "Rejected Twice" not in panel
    assert "Watched" not in panel


def test_the_tab_follows_the_watch_tab() -> None:
    keys = list(_tab_links(build_html_review(_rows(), _summary())))

    assert keys.index("bestof") == keys.index("watch") + 1


def test_the_most_listed_book_comes_first_and_ties_keep_the_review_order() -> None:
    rows = [
        _row(1, "Old Single", [_list(PW)], first_seen_date="2026-10-01"),
        _row(2, "New Single", [_list(GOODREADS)], first_seen_date="2026-11-20"),
        _row(3, "Triple", [_list(PW), _list(GOODREADS), _list(KIRKUS)], first_seen_date="2026-09-01"),
        _row(4, "Double", [_list(PW), _list(KIRKUS)], first_seen_date="2026-11-01"),
    ]

    html = build_html_review(rows, _summary())

    # The timeline lists the newest date first: New Single before Old Single.
    assert _titles(_panel(html, "all")) == ["New Single", "Double", "Old Single", "Triple"]
    assert _titles(_panel(html, "bestof")) == ["Triple", "Double", "New Single", "Old Single"]


def test_the_date_column_counts_the_lists_and_the_source_column_names_them() -> None:
    html = build_html_review(_rows(), _summary())
    panel = _panel(html, "bestof")

    assert '<span class="plain" data-key="added">Списков</span>' in panel
    assert "Добавлено" not in panel
    two_lists = panel.split('<span class="title">Two Lists</span>', 1)[1].split("</summary>", 1)[0]
    assert '<span class="num c-added c-lists">2</span>' in two_lists
    assert f'<span class="source-cell" title="{GOODREADS}, {PW}">Goodreads, PW Best Books</span>' in two_lists
    # Plain text only: no flag, no link, no mark beside the names.
    assert "source-flag" not in two_lists
    assert "<a " not in two_lists
    # The timeline keeps the added date and the primary source.
    assert '<span class="plain" data-key="added">Добавлено</span>' in _panel(html, "all")


def test_a_list_without_a_short_name_shows_its_full_name() -> None:
    html = build_html_review([_row(1, "Book", [_list("Some Best List 2026")])], _summary())

    assert '<span class="source-cell" title="Some Best List 2026">Some Best List 2026</span>' in _panel(html, "bestof")


def test_the_note_counts_the_listed_the_decided_and_the_shown_books() -> None:
    html = build_html_review(_rows(), _summary())

    # Five books on a 2026 list: the rejected and the watched one have a decision.
    assert '<p class="tab-note">В списках 5 книг: по 2 решение уже принято, здесь остальные 3.</p>' in html


@pytest.mark.parametrize(
    ("listed", "word"),
    [(1, "книга"), (2, "книги"), (4, "книги"), (5, "книг"), (11, "книг"), (12, "книг"), (21, "книга"), (22, "книги")],
)
def test_the_note_puts_the_book_count_in_the_right_plural(listed: int, word: str) -> None:
    assert best_of_note(listed, 0, listed) == (
        f"В списках {listed} {word}: по 0 решение уже принято, здесь остальные {listed}."
    )


# ── A seasonal tab ───────────────────────────────────────────────────────────


def test_no_tab_panel_or_style_when_every_listed_book_has_a_decision() -> None:
    rows = [
        _row(1, "Unlisted", []),
        _row(2, "Rejected", [_list(PW)], status="reject"),
        _row(3, "Interested", [_list(GOODREADS)], status="interested"),
    ]

    html = build_html_review(rows, _summary())

    assert "bestof" not in html
    assert "Лучшее за" not in html
    assert "c-lists" not in html


def test_an_anticipated_list_alone_makes_no_tab() -> None:
    rows = [
        _row(1, "Unlisted", []),
        _row(2, "Anticipated", [_list("Most Anticipated 2027", year=2027, kind="anticipated")]),
    ]

    html = build_html_review(rows, _summary())

    assert "bestof" not in html
    assert "Лучшее за" not in html


def test_the_page_with_the_tab_has_the_phone_label_of_the_count() -> None:
    html = build_html_review(_rows(), _summary())

    assert '.cand .c-lists::before { content: "Списков: "; }' in html


def test_a_long_list_name_wraps_in_the_source_cell_only_on_the_page_with_the_tab() -> None:
    with_tab = build_html_review(_rows(), _summary())
    without_tab = build_html_review([_row(1, "Unlisted", [])], _summary())

    assert BEST_OF_SOURCE_WRAP_STYLE in with_tab
    assert BEST_OF_SOURCE_WRAP_STYLE not in without_tab


# ── Rights-only leads ────────────────────────────────────────────────────────


def test_a_rights_only_lead_on_a_later_list_neither_appears_nor_sets_the_year() -> None:
    rows = [
        _row(1, "Listed Book", [_list(PW)]),
        _row(2, "Rights Lead", [_list("PW Best Books 2027", year=2027)], rights_lead_only=True),
    ]

    html = build_html_review(rows, _summary())
    panel = _panel(html, "bestof")

    assert _tab_links(html)["bestof"] == ("Лучшее за 2026", "1")
    assert _titles(panel) == ["Listed Book"]
    assert "Лучшее за 2027" not in html
    assert "Rights Lead" in _panel(html, "leads")


def test_a_rights_only_lead_on_a_list_alone_makes_no_tab_or_style() -> None:
    rows = [
        _row(1, "Unlisted", []),
        _row(2, "Rights Lead", [_list(PW)], rights_lead_only=True),
    ]

    html = build_html_review(rows, _summary())

    assert "Лучшее за" not in html
    assert BEST_OF_SOURCE_WRAP_STYLE not in html


# ── The year ─────────────────────────────────────────────────────────────────


def test_the_latest_list_year_names_the_tab_and_only_its_lists_count() -> None:
    rows = [
        _row(1, "Last Year Only", [_list("PW Best Books 2025", year=2025)]),
        _row(
            2,
            "Both Years",
            [
                _list("PW Best Books 2025", year=2025),
                _list("Goodreads Choice Awards 2025 Nonfiction", year=2025),
                _list(PW),
            ],
        ),
        _row(3, "This Year", [_list(PW), _list(GOODREADS)]),
    ]

    html = build_html_review(rows, _summary())
    panel = _panel(html, "bestof")

    assert _tab_links(html)["bestof"] == ("Лучшее за 2026", "2")
    assert _titles(panel) == ["This Year", "Both Years"]
    both_years = panel.split('<span class="title">Both Years</span>', 1)[1].split("</summary>", 1)[0]
    assert '<span class="num c-added c-lists">1</span>' in both_years
    assert f'title="{PW}">PW Best Books</span>' in both_years
    assert "В списках 2 книги: по 0 решение уже принято, здесь остальные 2." in html

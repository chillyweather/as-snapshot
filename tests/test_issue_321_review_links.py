from __future__ import annotations

import re
from pathlib import Path

import pytest
from state_store_support import seed_state

from autoscout.json_io import write_json
from autoscout.review_cards import CardQuery
from autoscout.review_cards import read_cards
from autoscout.review_rendering import render_review


def _candidate(**overrides):
    candidate = {
        "identity_key": "final-fantasy-vii-rebirth|square-enix",
        "title": "Final Fantasy VII Rebirth: Material Ultimania",
        "primary_authors": ["Square Enix"],
        "update_delta": "new",
        "priority_label": "C",
        "independent_signal_count": 1,
        "russian_edition_status": "not found in Russian",
        "content_description": "Иллюстрированный производственный архив видеоигры.",
        "description_provenance": {
            "provenance": "codex-generated",
            "evidence_basis": ["https://example.test/hardcover-nonfiction-ranking"],
        },
        "source_evidence": [
            {
                "source_name": "Publishers Weekly Hardcover Frontlist Nonfiction",
                "source_url": "https://example.test/hardcover-nonfiction-ranking",
                "evidence_url": "https://example.test/hardcover-nonfiction-ranking",
                "evidence_note": "Ranked on the weekly nonfiction list.",
            }
        ],
    }
    candidate.update(overrides)
    return candidate


def _render(tmp_path: Path, candidate: dict, *others: dict) -> str:
    write_json(tmp_path / "scouting-candidates.json", [candidate, *others])
    write_json(tmp_path / "run-summary.json", {"run_date": "2026-07-28", "editor_facing_count": 1 + len(others)})
    assert render_review(tmp_path) == 0
    return (tmp_path / "weekly-review.html").read_text(encoding="utf-8")


def test_ranking_evidence_is_not_labelled_as_a_book_page(tmp_path: Path) -> None:
    html = _render(tmp_path, _candidate())

    assert "<dt>Страница книги</dt>" not in html
    assert "<dt>Основной источник</dt>" in html
    assert "Publishers Weekly Hardcover Frontlist Nonfiction" in html
    assert (
        '<a href="https://example.test/hardcover-nonfiction-ranking" target="_blank" rel="noopener noreferrer">'
    ) in html


def test_unverified_publisher_provenance_is_not_a_book_page(tmp_path: Path) -> None:
    html = _render(
        tmp_path,
        _candidate(publisher_provenance="https://publisher.example.test/final-fantasy-vii-rebirth"),
        # Another book on the same ranking makes it a list (#1204).
        _other_book(_candidate()["source_evidence"]),
    )

    assert "<dt>Страница книги</dt>" not in html
    assert "publisher.example.test" not in html
    assert (
        '<dt>Основной источник</dt><dd><a href="https://example.test/hardcover-nonfiction-ranking" '
        'target="_blank" rel="noopener noreferrer">Publishers Weekly Hardcover Frontlist Nonfiction</a>'
        " (страница списка)</dd>"
    ) in html
    assert html.count("<a ") == html.count('target="_blank" rel="noopener noreferrer"')


# ── #1204: the source line links the book's own page, never a list as the book's ──

KIRKUS_LIST = "https://www.kirkusreviews.com/discover-books/nonfiction"
KIRKUS_BOOK = "https://www.kirkusreviews.com/book-reviews/jonny-thomson/the-art-of-enough/"
BOOKMARKS_LIST = "https://bookmarks.reviews/category/non-fiction/"
PM_DEALS = "https://www.publishersmarketplace.com/deals/"
PM_DEALMAKER = "https://www.publishersmarketplace.com/dealmakers/detail.cgi?id=668"
LIST_NOTE = " (страница списка)"


def _entry(name: str, source_url: str, evidence_url: str) -> dict:
    return {
        "source_name": name,
        "source_url": source_url,
        "evidence_url": evidence_url,
        "evidence_note": "Named by the source.",
    }


def _with_source(name: str, source_url: str, evidence_url: str, **overrides):
    return _candidate(source_evidence=[_entry(name, source_url, evidence_url)], **overrides)


def _other_book(source_evidence: list[dict]) -> dict:
    """Another book the same source entries name."""
    return _candidate(
        identity_key="the-other-book|someone-else",
        title="The Other Book",
        primary_authors=["Someone Else"],
        source_evidence=source_evidence,
    )


def _anchor(url: str, text: str) -> str:
    return f'<a href="{url}" target="_blank" rel="noopener noreferrer">{text}</a>'


def _source_column(html: str) -> str:
    return re.search(r'<span class="source-cell[^"]*" title="[^"]*">.*?</a></span>', html, flags=re.S).group(0)


def _source_columns(html: str) -> list[str]:
    return re.findall(r'<span class="source-cell[^"]*" title="[^"]*">.*?</a></span>', html, flags=re.S)


def _source_details(html: str) -> list[str]:
    return re.findall(r"<dt>Основной источник</dt><dd>(.*?)</dd>", html, flags=re.S)


def _source_detail(html: str) -> str:
    return re.search(r"<dt>Основной источник</dt><dd>(.*?)</dd>", html, flags=re.S).group(1)


def _links_detail(html: str) -> str:
    return re.search(r"<dt>Ссылки</dt><dd>(.*?)</dd>", html, flags=re.S).group(1)


def _markdown(tmp_path: Path) -> str:
    return (tmp_path / "weekly-review.md").read_text(encoding="utf-8")


def _card_source(tmp_path: Path, title: str = "Final Fantasy VII Rebirth: Material Ultimania") -> dict:
    result = read_cards(tmp_path, CardQuery())
    return next(card["source"] for card in result["cards"] if card["title"] == title)


def test_a_per_book_evidence_link_is_the_source_line_link(tmp_path: Path) -> None:
    html = _render(tmp_path, _with_source("Kirkus Reviews Coming Soon Nonfiction", KIRKUS_LIST, KIRKUS_BOOK))

    column = _source_column(html)
    assert f'href="{KIRKUS_BOOK}"' in column
    assert f'href="{KIRKUS_LIST}"' not in column
    assert 'title="Kirkus Reviews Coming Soon Nonfiction"' in column
    assert _source_detail(html) == _anchor(KIRKUS_BOOK, "Kirkus Reviews Coming Soon Nonfiction")
    assert "страница списка" not in html
    assert f"Kirkus Reviews Coming Soon Nonfiction ({KIRKUS_BOOK}) |" in _markdown(tmp_path)
    assert _card_source(tmp_path) == {
        "name": "Kirkus Reviews Coming Soon Nonfiction",
        "url": KIRKUS_BOOK,
        "is_list_page": False,
    }


@pytest.mark.parametrize(
    "evidence_url",
    [
        BOOKMARKS_LIST,
        "https://BookMarks.reviews/category/non-fiction",
        "http://www.bookmarks.reviews/category/non-fiction/",
        "",
    ],
    ids=["same", "trailing-slash-and-host-case", "scheme-and-www", "empty"],
)
def test_a_list_only_record_links_the_list_and_says_so(tmp_path: Path, evidence_url: str) -> None:
    name = "BookMarks (LitHub) – New Nonfiction"
    # Another book read from the same page makes it a list (#1204).
    html = _render(
        tmp_path, _with_source(name, BOOKMARKS_LIST, evidence_url), _other_book([_entry(name, BOOKMARKS_LIST, "")])
    )

    for column in _source_columns(html):
        assert f'href="{BOOKMARKS_LIST}"' in column
        assert f'title="{name}{LIST_NOTE}"' in column
    assert set(_source_details(html)) == {_anchor(BOOKMARKS_LIST, name) + LIST_NOTE}
    assert _markdown(tmp_path).count(f"{name} ({BOOKMARKS_LIST}){LIST_NOTE} |") == 2
    assert _card_source(tmp_path) == {"name": name, "url": BOOKMARKS_LIST, "is_list_page": True}


def test_a_pm_dealmaker_page_leaves_the_source_line_as_it_was(tmp_path: Path) -> None:
    name = "Publishers Marketplace Deals"
    html = _render(tmp_path, _with_source(name, PM_DEALS, PM_DEALMAKER))

    column = _source_column(html)
    assert f'href="{PM_DEALS}"' in column
    assert f'title="{name}"' in column
    assert _source_detail(html) == _anchor(PM_DEALS, name)
    assert "страница списка" not in html
    assert f"{name} ({PM_DEALS}) |" in _markdown(tmp_path)
    assert _card_source(tmp_path) == {"name": name, "url": PM_DEALS, "is_list_page": False}


def test_a_relative_evidence_link_is_resolved_against_the_source_url(tmp_path: Path) -> None:
    name = "Publishers Marketplace Rights Offerings"
    html = _render(
        tmp_path,
        _with_source(name, "https://www.publishersmarketplace.com/rights/", "/rights/display.cgi?no=23107"),
    )

    book = "https://www.publishersmarketplace.com/rights/display.cgi?no=23107"
    assert f'href="{book}"' in _source_column(html)
    assert _source_detail(html) == _anchor(book, name)
    assert _card_source(tmp_path)["url"] == book


def test_the_source_line_takes_the_shown_source_s_entry_primary_signal_first(tmp_path: Path) -> None:
    other_book = "https://other.example.test/books/the-art-of-enough"
    candidate = _with_source("Other Source", "https://other.example.test/list", other_book)
    candidate["primary_signal"] = {
        "source_name": "Kirkus Reviews Coming Soon Nonfiction",
        "source_url": KIRKUS_LIST,
        "evidence_url": KIRKUS_BOOK,
    }
    html = _render(tmp_path, candidate)

    assert _source_detail(html) == _anchor(KIRKUS_BOOK, "Kirkus Reviews Coming Soon Nonfiction")


def test_each_link_is_its_own_line_with_no_separator(tmp_path: Path) -> None:
    html = _render(tmp_path, _with_source("Kirkus Reviews Coming Soon Nonfiction", KIRKUS_LIST, KIRKUS_BOOK))

    links = _links_detail(html)
    lines = re.findall(r'<div class="link-line">(.*?)</div>', links)
    assert "".join(f'<div class="link-line">{line}</div>' for line in lines) == links
    assert len(lines) >= 2
    assert all(line.count("<a ") == 1 for line in lines)
    assert KIRKUS_BOOK in links
    assert "&middot;" not in links
    assert "·" not in links


INDIE_NAME = "Independent Press Top 40 Nonfiction"
INDIE_CHART = "https://www.indiepubs.org/top40"
INDIE_CSV = "https://www.indiepubs.org/s/independentpresstop40nonfiction-k53l.csv"
BOOKPAGE_NAME = "BookPage Nonfiction"
BOOKPAGE_REVIEW = "https://www.bookpage.com/reviews/sanctum-mark-oflaherty-review/"


def test_an_export_two_books_share_is_not_a_book_page(tmp_path: Path) -> None:
    entry = _entry(INDIE_NAME, INDIE_CHART, INDIE_CSV)
    html = _render(tmp_path, _candidate(source_evidence=[entry]), _other_book([entry]))

    assert INDIE_CSV not in "".join(_source_columns(html) + _source_details(html))
    for column in _source_columns(html):
        assert f'href="{INDIE_CHART}"' in column
        assert f'title="{INDIE_NAME}{LIST_NOTE}"' in column
    assert set(_source_details(html)) == {_anchor(INDIE_CHART, INDIE_NAME) + LIST_NOTE}
    assert _card_source(tmp_path) == {"name": INDIE_NAME, "url": INDIE_CHART, "is_list_page": True}


def test_a_review_read_from_its_own_page_is_the_book_page(tmp_path: Path) -> None:
    html = _render(tmp_path, _with_source(BOOKPAGE_NAME, BOOKPAGE_REVIEW, BOOKPAGE_REVIEW))

    column = _source_column(html)
    assert f'href="{BOOKPAGE_REVIEW}"' in column
    assert f'title="{BOOKPAGE_NAME}"' in column
    assert _source_detail(html) == _anchor(BOOKPAGE_REVIEW, BOOKPAGE_NAME)
    assert "страница списка" not in html
    assert f"{BOOKPAGE_NAME} ({BOOKPAGE_REVIEW}) |" in _markdown(tmp_path)
    assert _card_source(tmp_path) == {"name": BOOKPAGE_NAME, "url": BOOKPAGE_REVIEW, "is_list_page": False}


def test_one_page_two_books_are_read_from_is_a_list_even_as_evidence(tmp_path: Path) -> None:
    entry = _entry(BOOKPAGE_NAME, BOOKPAGE_REVIEW, BOOKPAGE_REVIEW)
    html = _render(tmp_path, _candidate(source_evidence=[entry]), _other_book([entry]))

    assert set(_source_details(html)) == {_anchor(BOOKPAGE_REVIEW, BOOKPAGE_NAME) + LIST_NOTE}
    assert _card_source(tmp_path) == {"name": BOOKPAGE_NAME, "url": BOOKPAGE_REVIEW, "is_list_page": True}


def test_a_later_entry_of_the_shown_source_gives_the_book_page(tmp_path: Path) -> None:
    name = "Kirkus Reviews Coming Soon Nonfiction"
    listed = _entry(name, KIRKUS_LIST, KIRKUS_LIST)
    html = _render(
        tmp_path,
        _candidate(source_evidence=[listed, _entry(name, KIRKUS_LIST, KIRKUS_BOOK)]),
        _other_book([listed]),
    )

    assert set(_source_details(html)) == {_anchor(KIRKUS_BOOK, name), _anchor(KIRKUS_LIST, name) + LIST_NOTE}
    assert _card_source(tmp_path) == {"name": name, "url": KIRKUS_BOOK, "is_list_page": False}
    assert _card_source(tmp_path, "The Other Book") == {"name": name, "url": KIRKUS_LIST, "is_list_page": True}


KINOKUNIYA_NAME = "Kinokuniya Weekly Ranking"
KINOKUNIYA_LIST = "https://www.kinokuniya.co.jp/disp/CKnRankingPageCList.jsp?dispNo=107002001&vTp=w"


def test_a_configured_list_with_a_query_is_the_list(tmp_path: Path) -> None:
    write_json(tmp_path / "scouting-candidates.json", [_with_source(KINOKUNIYA_NAME, KINOKUNIYA_LIST, KINOKUNIYA_LIST)])
    write_json(tmp_path / "run-summary.json", {"run_date": "2026-07-28", "editor_facing_count": 1})
    config = tmp_path / "config.json"
    write_json(config, {"sources": [{"name": KINOKUNIYA_NAME, "url": KINOKUNIYA_LIST}]})
    assert render_review(tmp_path, config_path=config) == 0
    html = (tmp_path / "weekly-review.html").read_text(encoding="utf-8")

    assert _source_detail(html) == _anchor(KINOKUNIYA_LIST.replace("&", "&amp;"), KINOKUNIYA_NAME) + LIST_NOTE
    assert _card_source(tmp_path) == {"name": KINOKUNIYA_NAME, "url": KINOKUNIYA_LIST, "is_list_page": True}


def test_a_data_file_one_book_names_is_not_its_page(tmp_path: Path) -> None:
    html = _render(tmp_path, _with_source(INDIE_NAME, INDIE_CHART, INDIE_CSV))

    assert INDIE_CSV not in "".join(_source_columns(html) + _source_details(html))
    assert _source_detail(html) == _anchor(INDIE_CHART, INDIE_NAME)
    assert _card_source(tmp_path) == {"name": INDIE_NAME, "url": INDIE_CHART, "is_list_page": False}


def test_a_list_one_shown_and_one_excluded_book_name_is_the_list(tmp_path: Path) -> None:
    name = "BookMarks (LitHub) – New Nonfiction"
    write_json(
        tmp_path / "internal-exclusions.json",
        [
            {
                "identity_key": "the-excluded-book|someone-else",
                "title": "The Excluded Book",
                "primary_authors": ["Someone Else"],
                "exclusion_reason": "found in Russian",
                "exclusion_date": "2026-07-28",
                "evidence": [_entry(name, BOOKMARKS_LIST, BOOKMARKS_LIST)],
            }
        ],
    )
    html = _render(tmp_path, _with_source(name, BOOKMARKS_LIST, BOOKMARKS_LIST))

    assert _source_detail(html) == _anchor(BOOKMARKS_LIST, name) + LIST_NOTE
    assert _card_source(tmp_path) == {"name": name, "url": BOOKMARKS_LIST, "is_list_page": True}


MAHALIA_REVIEW = "https://www.bookpage.com/reviews/mahalia-jackson-timothy-b-tyson-mary-d-williams-book-review/"
MAHALIA_AUTHORS = ["Timothy B. Tyson", "Mary D. Williams"]
MAHALIA_SHORT = "Mahalia Jackson"
MAHALIA_FULL = "Mahalia Jackson, Moving On Up a Little Higher"


def _mahalia(title: str, identity_key: str, authors: list[str]) -> dict:
    return _candidate(
        identity_key=identity_key,
        title=title,
        primary_authors=authors,
        source_evidence=[_entry(BOOKPAGE_NAME, MAHALIA_REVIEW, MAHALIA_REVIEW)],
    )


def test_a_short_and_a_full_title_of_one_book_on_one_review_are_one_book(tmp_path: Path) -> None:
    _render(
        tmp_path,
        _mahalia(MAHALIA_SHORT, "mahalia-jackson|tyson", MAHALIA_AUTHORS),
        _mahalia(MAHALIA_FULL, "mahalia-jackson-moving-on-up|tyson", MAHALIA_AUTHORS),
    )

    for title in (MAHALIA_SHORT, MAHALIA_FULL):
        assert _card_source(tmp_path, title) == {"name": BOOKPAGE_NAME, "url": MAHALIA_REVIEW, "is_list_page": False}


def test_a_title_prefix_by_other_authors_on_one_page_is_another_book(tmp_path: Path) -> None:
    _render(
        tmp_path,
        _mahalia(MAHALIA_SHORT, "mahalia-jackson|tyson", MAHALIA_AUTHORS),
        _mahalia(MAHALIA_FULL, "mahalia-jackson-moving-on-up|someone-else", ["Someone Else"]),
    )

    for title in (MAHALIA_SHORT, MAHALIA_FULL):
        assert _card_source(tmp_path, title) == {"name": BOOKPAGE_NAME, "url": MAHALIA_REVIEW, "is_list_page": True}


def test_an_old_history_record_with_one_evidence_object_counts_for_the_list(tmp_path: Path) -> None:
    name = "BookMarks (LitHub) – New Nonfiction"
    state_dir = tmp_path / "state"
    output_dir = tmp_path / "output"
    output_dir.mkdir()
    old = {
        "identity_key": "the-old-book|someone-else",
        "title": "The Old Book",
        "primary_authors": ["Someone Else"],
        "first_seen": "2026-06-01",
        "last_seen": "2026-06-01",
        "source_evidence": _entry(name, BOOKMARKS_LIST, BOOKMARKS_LIST),
    }
    seed_state(state_dir, candidate_history=[old])
    write_json(output_dir / "scouting-candidates.json", [_with_source(name, BOOKMARKS_LIST, BOOKMARKS_LIST)])
    write_json(output_dir / "run-summary.json", {"run_date": "2026-07-28", "editor_facing_count": 1})
    assert render_review(output_dir, state_dir) == 0
    html = (output_dir / "weekly-review.html").read_text(encoding="utf-8")

    assert _source_details(html) == [_anchor(BOOKMARKS_LIST, name) + LIST_NOTE] * 2
    for title in ("Final Fantasy VII Rebirth: Material Ultimania", "The Old Book"):
        assert _card_source(state_dir, title) == {"name": name, "url": BOOKMARKS_LIST, "is_list_page": True}

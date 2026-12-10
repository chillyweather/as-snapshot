"""Only the books under a source's declared page categories are collected (#1205)."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from autoscout.collection_schedule import NOT_DUE_FIELD
from autoscout.collection_schedule import not_due_source_entry
from autoscout.config import resolve_weekly_portfolio_or_raise
from autoscout.config import validate_config
from autoscout.extraction_completeness import capture_has_listing_rows
from autoscout.model_qualification import collected_mentions
from autoscout.observed_extraction import publish_partial_artifact
from autoscout.observed_extraction import validate_extraction_artifact
from autoscout.page_category_allowlist import DROP_DUPLICATE_ROW
from autoscout.page_category_allowlist import DROP_OTHER_CATEGORY
from autoscout.page_category_allowlist import DROP_UNGROUNDED
from autoscout.page_category_allowlist import PageCategoryError
from autoscout.page_category_allowlist import filter_mentions
from autoscout.source_collection import SourceCollection
from autoscout.source_collection import _validate_page_shape
from autoscout.source_collectors.contract import extraction_contract
from autoscout.source_feasibility import CapturedSourceEvidence
from autoscout.source_feasibility import evaluate_source_feasibility
from autoscout.source_metadata import portable_source_metadata
from autoscout.source_row_history import row_count_departures

ROOT = Path(__file__).resolve().parents[1]
NBCC = "National Book Critics Circle Awards"
URL = "https://www.bookcritics.org/awards/"
HEADINGS = ["Nonfiction", "Biography", "Autobiography", "Criticism"]
PAGE = (ROOT / "tests/fixtures/issue-1205-nbcc-awards-page.html").read_text(encoding="utf-8")
ENTRIES = json.loads((ROOT / "tests/fixtures/issue-1205-nbcc-awards-extraction.json").read_text(encoding="utf-8"))


def _book(title: str, *authors: str, category: str = "Nonfiction", **fields: Any) -> dict[str, Any]:
    return {
        "title": title,
        "primary_authors": list(authors),
        "source_url": URL,
        "evidence_url": URL,
        "signal_type": "award",
        "signal_strength": "shortlist",
        "evidence_note": "2025 NBCC Award finalist.",
        "candidate_category": category,
        **fields,
    }


def _row(author: str, title: str, publisher: str = "Press") -> str:
    return (
        f'<li><h4>{author}</h4><div class="finalists-list-wrapper"><em>{title}</em> '
        f'<span class="publisher">{publisher}</span></div></li>'
    )


def _section(heading: str, *rows: str) -> str:
    return f'<ul><li><h3 class="award-title">{heading}</h3><ul class="finalists-list">{"".join(rows)}</ul></li></ul>'


def _source(*headings: str, **fields: Any) -> dict[str, Any]:
    return {
        "name": "Prize",
        "family": "award",
        "url": URL,
        "language": "en",
        "page_category_allowlist": list(headings or ("Nonfiction",)),
        **fields,
    }


def _filter(html: str, *books: dict[str, Any], headings: tuple[str, ...] = ("Nonfiction",)) -> tuple[Any, list[str]]:
    kept, dropped = filter_mentions(list(books), html, _source(*headings))
    return [(book["title"], book["candidate_category"]) for book in kept], [reason for _book, reason in dropped]


def _reason(html: str, book: dict[str, Any]) -> str:
    """The drop reason of *book*, beside one entry the page grounds."""
    html += _section("Nonfiction", _row("Ann Anchor", "The Anchor"))
    kept, reasons = _filter(html, _book("The Anchor", "Ann Anchor"), book)
    assert ("The Anchor", "Nonfiction") in kept
    return reasons[0] if reasons else "kept"


# --- the real page ---------------------------------------------------------


def test_the_real_page_keeps_its_forty_nonfiction_books() -> None:
    kept, dropped = filter_mentions(ENTRIES, PAGE, _source(*HEADINGS))

    assert len(ENTRIES) == 78
    assert Counter((book["candidate_category"], book["signal_strength"]) for book in kept) == {
        (heading, strength): count
        for heading in HEADINGS
        for strength, count in (("winner", 1), ("shortlist", 4), ("minor mention", 5))
    }
    reasons = Counter(reason for _book, reason in dropped)
    assert reasons == {DROP_OTHER_CATEGORY: 37, DROP_DUPLICATE_ROW: 1}
    # The page lists it under Criticism and under the translation prize.
    assert [book["candidate_category"] for book in kept if book["title"].startswith("Exophony")] == ["Criticism"]


def test_the_filter_changes_nothing_but_the_category() -> None:
    by_title = {book["title"]: book for book in ENTRIES if book["candidate_category"] in HEADINGS}
    kept, _dropped = filter_mentions(ENTRIES, PAGE, _source(*HEADINGS))

    assert kept == [by_title[book["title"]] for book in kept]


@pytest.mark.parametrize("label", ["Poetry", "adult nonfiction", ""])
def test_the_label_of_the_extractor_decides_nothing(label: str) -> None:
    relabelled = [{**book, "candidate_category": label} for book in ENTRIES]
    kept, _dropped = filter_mentions(relabelled, PAGE, _source(*HEADINGS))

    assert Counter(book["candidate_category"] for book in kept) == dict.fromkeys(HEADINGS, 10)


# --- one entry -------------------------------------------------------------


def test_a_novel_labelled_nonfiction_is_dropped_and_nonfiction_labelled_fiction_is_kept() -> None:
    html = _section("Fiction", _row("Nell Novel", "The Novel")) + _section("Nonfiction", _row("Fay Fact", "The Facts"))

    assert _filter(
        html,
        _book("The Novel", "Nell Novel", category="Nonfiction"),
        _book("The Facts", "Fay Fact", category="Fiction"),
    ) == ([("The Facts", "Nonfiction")], [DROP_OTHER_CATEGORY])


def test_a_title_and_an_author_of_two_rows_do_not_ground_an_entry() -> None:
    html = _section("Nonfiction", _row("Ada One", "First Book"), _row("Bea Two", "Second Book"))

    assert _reason(html, _book("First Book", "Bea Two")) == DROP_UNGROUNDED


@pytest.mark.parametrize(
    ("title", "author"),
    [("Night", "Ada One"), ("Night Watch", "Ada"), ("", "Ada One"), ("Press", "Ada One Night Watch"), ("?", "Ada One")],
)
def test_a_part_of_a_title_or_a_name_does_not_ground_an_entry(title: str, author: str) -> None:
    assert _reason(_section("Nonfiction", _row("Ada One", "Night Watch")), _book(title, author)) == DROP_UNGROUNDED


def test_an_entry_without_an_author_is_not_grounded() -> None:
    assert _reason(_section("Nonfiction", _row("Ada One", "Night Watch")), _book("Night Watch")) == DROP_UNGROUNDED


@pytest.mark.parametrize(
    "title",
    [
        "Hayek’s  BASTARDS – race, gold",
        "Hayek's Bastards: Race, Gold",
        "Hayek's Bastards",
        "Hayek's Bastards - Race, Gold",
    ],
)
def test_case_quotes_dashes_spaces_and_a_left_out_subtitle_do_not_matter(title: str) -> None:
    html = _section("Nonfiction", _row("Quinn Slobodian", "Hayek's Bastards: Race,&nbsp;Gold"))

    assert _reason(html, _book(title, "Quinn Slobodian")) == "kept"


def test_another_subtitle_is_another_book() -> None:
    html = _section("Nonfiction", _row("Ada One", "Essays: First Series"))

    assert _reason(html, _book("Essays: Second Series", "Ada One")) == DROP_UNGROUNDED


@pytest.mark.parametrize(
    ("line", "authors"),
    [
        ("Yoko Tawada, translated from the Japanese by Lisa Hofmann-Kuroda", ["Yoko Tawada"]),
        ("Yoko Tawada, translated from the Japanese by Lisa Hofmann-Kuroda", ["Yoko Tawada", "Lisa Hofmann-Kuroda"]),
        ("Yoko Tawada (translated by Lisa Hofmann-Kuroda)", ["Yoko Tawada"]),
        ("Gregory Jusdanis and Peter Jeffreys", ["Gregory Jusdanis", "Peter Jeffreys"]),
        ("Gregory Jusdanis and Peter Jeffreys", ["Gregory Jusdanis & Peter Jeffreys"]),
        ("Gregory Jusdanis and Peter Jeffreys", ["Peter Jeffreys"]),
        ("A.S. Hamrah", ["A. S. Hamrah"]),
        ("Honorée Fanonne Jeffers", ["Honoree Fanonne Jeffers"]),
        ("Kang, Han", ["Han Kang"]),
    ],
)
def test_an_author_line_names_its_people(line: str, authors: list[str]) -> None:
    assert _reason(_section("Nonfiction", _row(line, "The Book")), _book("The Book", *authors)) == "kept"


@pytest.mark.parametrize("authors", [["Lisa Hofmann-Kuroda"], ["Yoko Tawada", "Someone Else"]])
def test_a_translator_alone_or_an_unnamed_coauthor_is_refused(authors: list[str]) -> None:
    html = _section("Nonfiction", _row("Yoko Tawada, translated from the Japanese by Lisa Hofmann-Kuroda", "The Book"))

    assert _reason(html, _book("The Book", *authors)) == DROP_UNGROUNDED


# The NBCC page's two markups, and other ways to set one book.
ROWS = {
    "an NBCC finalist": f"<ul>{_row('Ada One', 'Night Watch', 'Penguin Press')}</ul>",
    "an NBCC winner": '<h4>Ada One</h4> <p class="book-title">Night Watch</p> <p class="text">Penguin Press</p>',
    "bare elements": "<h4>Ada One</h4><p><em>Night Watch</em> <span>Penguin Press</span></p>",
    "the title first": "<ul><li><em>Night Watch</em><h4>Ada One</h4><span>Penguin Press</span></li></ul>",
    "a byline in one line": "<ul><li><em>Night Watch</em> by <span>Ada One</span> (<i>Penguin Press</i>)</li></ul>",
    "a line of title and author": "<ul><li><p><em>Night Watch</em>, <span>Ada One</span></p><i>Penguin Press</i></li></ul>",
    "a line of author and title": "<ul><li><p><span>Ada One</span>, <em>Night Watch</em></p><i>Penguin Press</i></li></ul>",
    "a title with markup": "<ul><li><h4>Ada One</h4><em>Night <b>Watch</b></em><i>Penguin Press</i></li></ul>",
    "a byline with a link": "<ul><li><h4>by <a>Ada One</a></h4><em>Night Watch</em><i>Penguin Press</i></li></ul>",
    "a credit inside the author line": "<ul><li><h4><a>Ada One</a>, translated from the Czech by <a>Tom T</a></h4><em>Night Watch</em><i>Penguin Press</i></li></ul>",
    "a credit of its own": "<ul><li><h4>Ada One</h4><p>Translated by Tom T</p><em>Night Watch</em><i>Penguin Press</i></li></ul>",
    "a table row": "<table><tr><td>Ada One<td>Night Watch<td>Penguin Press</table>",
}


@pytest.mark.parametrize("wrong", [("Penguin Press", "Ada One"), ("Night Watch", "Penguin Press")])
@pytest.mark.parametrize("wrong_first", [True, False])
@pytest.mark.parametrize("row", list(ROWS.values()), ids=list(ROWS))
def test_a_publisher_is_never_the_title_or_the_author(row: str, wrong_first: bool, wrong: tuple[str, str]) -> None:
    entries = [_book("Night Watch", "Ada One"), _book(*wrong)]

    kept, dropped = filter_mentions(
        entries[::-1] if wrong_first else entries, f"<main><h3>Nonfiction</h3>{row}</main>", _source()
    )

    assert kept == [entries[0]]
    assert dropped == [(entries[1], DROP_UNGROUNDED)]


@pytest.mark.parametrize(
    "row",
    [
        "<ul><li><h4>Ada One</h4>Night Watch <span>Penguin Press</span></li></ul>",
        "<h4>Ada One</h4>Night Watch<p>Penguin Press</p>",
        "<h4>Ada One</h4><ul><li>Night Watch</li></ul><p>Penguin Press</p>",
    ],
)
def test_a_publisher_is_not_the_title_of_a_row_whose_title_has_no_element(row: str) -> None:
    assert _reason(f"<main><h3>Nonfiction</h3>{row}</main>", _book("Penguin Press", "Ada One")) == DROP_UNGROUNDED


def test_a_publisher_is_not_the_title_of_a_book_named_after_its_author() -> None:
    html = _section("Nonfiction", _row("Ada One", "Ada One", "Penguin Press"))

    assert _reason(html, _book("Ada One", "Ada One")) == "kept"
    assert _reason(html, _book("Penguin Press", "Ada One")) == DROP_UNGROUNDED


@pytest.mark.parametrize("wrong_first", [True, False])
def test_no_publisher_of_the_real_page_takes_the_row_of_its_book(wrong_first: bool) -> None:
    wrong = [
        _book(publisher, *book["primary_authors"])
        for book in ENTRIES
        for publisher in ("Penguin Press", "Random House", "Doubleday", "Farrar, Straus and Giroux", "W. W. Norton")
    ]

    kept, dropped = filter_mentions([*wrong, *ENTRIES] if wrong_first else [*ENTRIES, *wrong], PAGE, _source(*HEADINGS))

    assert kept == filter_mentions(ENTRIES, PAGE, _source(*HEADINGS))[0]
    assert Counter(reason for _book, reason in dropped)[DROP_UNGROUNDED] == len(wrong)


# --- sections --------------------------------------------------------------

SECTION_LEAKS = {
    "the next section": _section("Nonfiction") + _section("Poetry", _row("Pia Poet", "Poems")),
    "a sibling heading": f"<h3>Nonfiction</h3><h3>Poetry</h3><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "bare elements": "<div><h3>Nonfiction</h3><h4>Ann A</h4><p>A</p><h3>Poetry</h3><h4>Pia Poet</h4><p>Poems</p></div>",
    "a lifetime prize": _section("Nonfiction") + _section("Ivan Sandrof Award", _row("Pia Poet", "Poems")),
    "a heading of a higher level": f"<h3>Nonfiction</h3><h2>More</h2><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a hidden heading": f"<h3>Nonfiction</h3><h3 hidden>Poetry</h3><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a wrapped heading": f"<h3>Nonfiction</h3><div><h3>Poetry</h3></div><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a deeper heading": f"<h3>Nonfiction</h3><ul>{_row('Ann A', 'A')}</ul><h4>Poetry</h4><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a wrapped deeper heading": f"<h3>Nonfiction</h3><div><h4>Poetry</h4></div><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a deeper heading in a list": f"<h3>Nonfiction</h3><ul><li><h4>Poetry</h4><ul>{_row('Pia Poet', 'Poems')}</ul></li></ul>",
    "a deeper heading over bare text": "<h3>Nonfiction</h3><h4>Poetry</h4><p>Pia Poet</p><p>Poems</p>",
    "a bold label": f"<h3>Nonfiction</h3><p><strong>Poetry</strong></p><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "the end of its element": f"<div><h3>Nonfiction</h3></div><footer><ul>{_row('Pia Poet', 'Poems')}</ul></footer>",
    "an unclosed list item": f"<ul><li><h3>Nonfiction</h3><li><h3>Poetry</h3><ul>{_row('Pia Poet', 'Poems')}</ul></ul>",
    "a hidden deeper heading": f"<h3>Nonfiction</h3><h4 hidden>Poetry</h4><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a hidden deeper heading after a row": "<h3>Nonfiction</h3><h4>Ann A</h4><p>A</p><h4 hidden>Poetry</h4><h4>Pia Poet</h4><p>Poems</p>",
    "a wrapped hidden deeper heading": f"<h3>Nonfiction</h3><div><h4 hidden>Poetry</h4></div><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a deeper heading in a hidden container": f"<h3>Nonfiction</h3><div hidden><h4>Poetry</h4></div><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a hidden deeper heading in a hidden list item": f"<h3>Nonfiction</h3><ul><li hidden><h4>Poetry</h4></li>{_row('Pia Poet', 'Poems')}</ul>",
    "a hidden deeper heading in a list item": "<h3>Nonfiction</h3><ul><li><h4 hidden>Poetry</h4><em>Poems</em><p>Pia Poet</p></li></ul>",
    "a hidden deeper heading over bare rows": "<h3>Nonfiction</h3><div><h4 hidden>Poetry</h4></div><h4>Pia Poet</h4><p>Poems</p>",
    "a hidden deeper heading in a wrapper after a row": "<h3>Nonfiction</h3><h4>Ann A</h4><p>A</p><div><h4 hidden>Poetry</h4></div><h4>Pia Poet</h4><p>Poems</p>",
    "a hidden bold label": f"<h3>Nonfiction</h3><p hidden><b>Poetry</b></p><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a bold label in a hidden element": f"<h3>Nonfiction</h3><p><b hidden>Poetry</b></p><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a deeper heading alone in a list item": f"<h3>Nonfiction</h3><ul><li><h4>Poetry</h4></li>{_row('Pia Poet', 'Poems')}</ul>",
    "a heading under a deeper heading": "<h3>Nonfiction</h3><h4>Poetry</h4><h5>Pia Poet</h5><p>Poems</p>",
    "a wrapped deeper heading over bare rows": "<h3>Nonfiction</h3><div><h4>Poetry</h4></div><h4>Pia Poet</h4><p>Poems</p>",
    "an intro and bare deeper rows": "<h3>Nonfiction</h3><h4>Poetry</h4><p>Intro</p><h5>Pia Poet</h5><p>Poems</p>",
    "an intro and wrapped deeper rows": "<h3>Nonfiction</h3><h4>Poetry</h4><p>Intro</p><div><h5>Cy C</h5><p>C</p></div><h4>Pia Poet</h4><p>Poems</p>",
    "an intro and a list": f"<h3>Nonfiction</h3><h4>Poetry</h4><p>Intro</p><ul>{_row('Pia Poet', 'Poems')}</ul>",
    "a wrapped intro and bare deeper rows": "<h3>Nonfiction</h3><div><h4>Poetry</h4><p>Intro</p></div><h5>Pia Poet</h5><p>Poems</p>",
    "a wrapped intro and wrapped deeper rows": "<h3>Nonfiction</h3><div><h4>Poetry</h4><p>Intro</p></div><div><h5>Pia Poet</h5><p>Poems</p></div>",
    "a wrapped intro and a deeper list": "<h3>Nonfiction</h3><div><h4>Poetry</h4><p>Intro</p></div><ul><li><h5>Pia Poet</h5><em>Poems</em></li></ul>",
    "a wrapped intro and a list": "<h3>Nonfiction</h3><div><h4>Poetry</h4><p>Intro</p></div><ul><li><b>Pia Poet</b><em>Poems</em></li></ul>",
    "a wrapped intro with its deeper rows": "<h3>Nonfiction</h3><div><h4>Poetry</h4><p>Intro</p><h5>Pia Poet</h5><p>Poems</p></div>",
    "an intro in a list item and bare deeper rows": "<h3>Nonfiction</h3><ul><li><h4>Poetry</h4><p>Intro</p></li></ul><h5>Pia Poet</h5><p>Poems</p>",
    "an intro and a deeper row in one list": "<h3>Nonfiction</h3><ul><li><h4>Poetry</h4><p>Intro</p></li><li><h5>Pia Poet</h5><p>Poems</p></li></ul>",
    "an intro and a row without a heading in one list": "<h3>Nonfiction</h3><ul><li><h4>Poetry</h4><p>Intro</p></li><li><b>Pia Poet</b><p>Poems</p></li></ul>",
    "an intro and deeper rows in one list item": "<h3>Nonfiction</h3><ul><li><h4>Poetry</h4><p>Intro</p><h5>Pia Poet</h5><p>Poems</p></li></ul>",
    "an intro and a table": "<h3>Nonfiction</h3><div><h4>Poetry</h4><p>Intro</p></div><table><tr><td>Pia Poet<td>Poems</table>",
    "rows after a deeper section": "<h3>Nonfiction</h3><h4>Poetry</h4><p>Intro</p><h5>Cy C</h5><p>C</p><h4>Pia Poet</h4><p>Poems</p>",
    "hidden text": f"<h3>Nonfiction</h3><ul hidden>{_row('Pia Poet', 'Poems')}</ul>",
}


@pytest.mark.parametrize("html", list(SECTION_LEAKS.values()), ids=list(SECTION_LEAKS))
def test_a_declared_heading_never_reaches_the_text_of_another(html: str) -> None:
    assert _reason(f"<main>{html}</main>", _book("Poems", "Pia Poet")) in {DROP_OTHER_CATEGORY, DROP_UNGROUNDED}


@pytest.mark.parametrize(
    "html",
    [
        "<div><h3>Nonfiction</h3><h4>Ann A</h4><p>A</p><h4>Bo B</h4><p class='book-title'><b>B</b></p></div>",
        "<h3>Nonfiction</h3><div class='card'><h4>Bo B</h4><em>B</em></div>",
        "<h3>Nonfiction</h3><ul><li><h4>Bo B</h4><em>B</em></li></ul><h4 hidden>Poetry</h4>",
        "<h3>Nonfiction</h3><div class='card'><h4>Bo B</h4><em>B</em></div><div hidden><h4>Poetry</h4></div>",
        "<h3>Nonfiction</h3><p hidden>Note</p><h4>Bo B</h4><p hidden><b>New</b></p><p>B</p>",
        "<h3>Nonfiction</h3><div><h4>Ann A</h4><em>A</em></div><div><h4>Bo B</h4><em>B</em></div>",
        "<h3>Nonfiction</h3><h4>Ann A</h4><p>A</p><h4>Bo B</h4><p>B</p><h5>Praise</h5><p>Good</p>",
        "<h3>Nonfiction</h3><table><tr><td>Bo B<td>B<tr><td>Ann A<td>A</table>",
        "<h3>Nonfiction</h3><ul><li><em>B</em><h4>Bo B</h4></ul>",
        "<h3><a href='/n'>NONFICTION</a></h3><svg><path d='M0'/><path d='M1'/></svg><ul><li><p>Bo B<p>B</ul>",
    ],
)
def test_the_usual_row_shapes_are_read(html: str) -> None:
    assert _reason(f"<main>{html}</main>", _book("B", "Bo B")) == "kept"


# --- one book in two categories --------------------------------------------


@pytest.mark.parametrize(
    ("label", "category"), [("Biography", "Biography"), ("Nonfiction", "Nonfiction"), ("Poetry", "Nonfiction")]
)
def test_a_book_in_two_declared_categories_takes_its_own_label_else_the_first(label: str, category: str) -> None:
    html = "".join(_section(heading, _row("Ann A", "A")) for heading in ("Nonfiction", "Biography", "Poetry"))

    kept, _reasons = _filter(html, _book("A", "Ann A", category=label), headings=("Biography", "Nonfiction"))

    assert kept == [("A", category)]


def test_a_second_entry_of_one_row_is_dropped_and_the_well_labelled_one_stays() -> None:
    html = _section("Nonfiction", _row("Ann A", "A")) + _section("Poetry", _row("Ann A", "A"))
    entries = [
        _book("A", "Ann A", category="Poetry", signal_strength="minor mention"),
        _book("A", "Ann A", category="Nonfiction", signal_strength="winner"),
    ]

    kept, dropped = filter_mentions(entries, html, _source())

    assert kept == [entries[1]]
    assert dropped == [(entries[0], DROP_DUPLICATE_ROW)]


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 0, 1), (0, 2, 1)])
def test_a_duplicate_entry_never_takes_the_row_of_another_label(order: tuple[int, ...]) -> None:
    html = _section("Nonfiction", _row("Ann A", "A")) + _section("Biography", _row("Ann A", "A"))
    entries = [
        _book("A", "Ann A", category="Nonfiction", signal_strength="winner"),
        _book("A", "Ann A", category="Nonfiction", signal_strength="minor mention"),
        _book("A", "Ann A", category="Biography", signal_strength="shortlist"),
    ]

    kept, dropped = filter_mentions([entries[index] for index in order], html, _source("Nonfiction", "Biography"))

    assert sorted(kept, key=entries.index) == [entries[0], entries[2]]
    assert dropped == [(entries[1], DROP_DUPLICATE_ROW)]


def test_a_second_entry_takes_the_row_of_another_category_no_entry_is_labelled_with() -> None:
    html = _section("Nonfiction", _row("Ann A", "A")) + _section("Biography", _row("Ann A", "A"))
    entries = [_book("A", "Ann A"), _book("A", "Ann A")]

    kept, dropped = _filter(html, *entries, headings=("Nonfiction", "Biography"))

    assert (kept, dropped) == ([("A", "Nonfiction"), ("A", "Biography")], [])


def test_a_book_keeps_one_entry_for_each_stage_the_page_lists_it_in() -> None:
    html = _section("Nonfiction", _row("Ann A", "A")) * 2

    assert _filter(html, _book("A", "Ann A"), _book("A", "Ann A")) == ([("A", "Nonfiction")] * 2, [])


# --- failures --------------------------------------------------------------


def test_a_missing_heading_refuses_the_page_by_name() -> None:
    with pytest.raises(PageCategoryError, match="'Biography', 'Criticism'") as error:
        _filter(
            _section("Nonfiction", _row("Ann A", "A")),
            _book("A", "Ann A"),
            headings=("Biography", "Nonfiction", "Criticism"),
        )
    assert error.value.reason_code == "page_category_heading_missing"


def test_an_extraction_without_one_grounded_entry_is_refused() -> None:
    with pytest.raises(PageCategoryError) as error:
        _filter(_section("Nonfiction", _row("Ann A", "A")), _book("B", "Bo B"))
    assert error.value.reason_code == "page_category_no_grounded_entry"


def test_a_page_nested_too_deeply_is_refused_not_read_in_part() -> None:
    with pytest.raises(PageCategoryError):
        _filter("<div>" * 5000 + _section("Nonfiction", _row("Ann A", "A")), _book("A", "Ann A"))


def test_a_source_without_the_declaration_is_unchanged() -> None:
    source = _source()
    del source["page_category_allowlist"]

    assert filter_mentions(ENTRIES, "<p>no headings</p>", source) == (ENTRIES, [])


# --- configuration ---------------------------------------------------------


def _config_errors(**fields: Any) -> list[str]:
    source = {
        **_source(access_status="open", check_frequency="annual", extraction_method="codex-extraction-replay"),
        **fields,
    }
    return [error for error in validate_config({"sources": [source]}) if "page_category_allowlist" in error]


@pytest.mark.parametrize("value", [[], "Nonfiction", [""], [" "], [1], ["Nonfiction", " nonfiction "], None, {}])
def test_a_malformed_declaration_is_refused_and_never_keeps_everything(value: Any) -> None:
    assert _config_errors(page_category_allowlist=value)
    with pytest.raises(PageCategoryError):
        filter_mentions(ENTRIES, PAGE, {**_source(), "page_category_allowlist": value})


@pytest.mark.parametrize(
    "fields",
    [
        {"extraction_method": "collector-fixture"},
        {"extraction_method": "nonfiction-fr-rss-live"},
        {"contract_family": "award-list"},
        {"metadata_exact_book_list": True},
        {"amazon_charts_weekly": True},
    ],
)
def test_the_declaration_is_for_agent_extraction_without_a_contract_family(fields: dict[str, Any]) -> None:
    assert _config_errors(**fields)


UNCHECKED = [
    {"fixture_candidates": [_book("Poems", "Pia Poet")]},
    {"collector_mentions": [_book("Poems", "Pia Poet")]},
    {"recorded_mentions_file": "recorded.json"},
    {"recorded_mentions_files": ["recorded.json"]},
]


@pytest.mark.parametrize("fields", UNCHECKED)
def test_the_declaration_refuses_mentions_without_a_captured_page(fields: dict[str, Any]) -> None:
    assert _config_errors(**fields)
    (name,) = fields
    assert _config_errors(**{name: type(fields[name])()}) == []
    undeclared = {"name": "Prize", "extraction_method": "recorded", **fields}
    assert not [error for error in validate_config({"sources": [undeclared]}) if "page_category" in error]


@pytest.mark.parametrize("method", ["codex-extraction-replay", "recorded", ""])
@pytest.mark.parametrize("fields", UNCHECKED)
def test_collection_takes_no_mention_past_the_page_check(tmp_path: Path, fields: dict[str, Any], method: str) -> None:
    (tmp_path / "recorded.json").write_text(json.dumps([_book("Poems", "Pia Poet")]), encoding="utf-8")

    result = _collect(tmp_path, PAGE, ENTRIES, method, fields)

    (run,) = result.source_runs
    assert (run["status"], run["debug_metadata"]["safe_failure_status"]) == (
        "failed",
        "page_category_declaration_unusable",
    )
    assert result.source_mentions == []


@pytest.mark.parametrize("config", ["current-weekly-pilot", "current-weekly-pilot-live", "current-weekly-live"])
def test_nbcc_declares_its_categories_in_every_configuration(config: str) -> None:
    path = ROOT / "configs" / f"{config}.json"
    resolved = resolve_weekly_portfolio_or_raise(json.loads(path.read_text(encoding="utf-8")), path)
    (source,) = [source for source in resolved["sources"] if source["name"] == NBCC]

    assert validate_config(resolved) == []
    assert source["page_category_allowlist"] == HEADINGS
    # The declaration reaches the work item, the replay configuration and a not-due night.
    assert portable_source_metadata(source)["page_category_allowlist"] == HEADINGS
    assert any("'Criticism'" in rule for rule in extraction_contract(source)["rules"])


# --- collection ------------------------------------------------------------


def _collect(
    tmp_path: Path,
    html: str,
    entries: list[dict[str, Any]],
    method: str,
    fields: dict[str, Any] | None = None,
    **artifact: Any,
) -> Any:
    capture = {"source_page": URL, "resolved_url": URL, "html": html}
    (tmp_path / "page.json").write_text(json.dumps(capture), encoding="utf-8")
    (tmp_path / "extraction.json").write_text(json.dumps({"entries": entries, **artifact}), encoding="utf-8")
    source = _source(
        *HEADINGS,
        active=True,
        access_status="open",
        extraction_method=method,
        check_frequency="annual",
        source_page_fixture_file="page.json",
        extraction_response_file="extraction.json",
        **({"enable_live": True} if method == "agent-extraction-live" else {}),
        **(fields or {}),
    )
    return SourceCollection(tmp_path / "config.json", tmp_path / "out", "2026-11-29").collect([source])


METHODS = ["codex-extraction-replay", "agent-extraction", "agent-extraction-replay"]


@pytest.mark.parametrize("method", METHODS)
def test_every_collector_keeps_the_declared_books_and_records_the_drops(tmp_path: Path, method: str) -> None:
    result = _collect(tmp_path, PAGE, ENTRIES, method)

    (run,) = result.source_runs
    assert run["status"] == "collected"
    assert (run["valid_mention_count"], run["extracted_mention_count"], run["dropped_mention_count"]) == (40, 78, 38)
    assert Counter(mention["candidate_category"] for mention in result.source_mentions) == dict.fromkeys(HEADINGS, 10)
    assert run["debug_metadata"]["page_category"] == {
        "page_row_count": 40,
        "kept_count": 40,
        "drop_counts": {DROP_OTHER_CATEGORY: 37, DROP_DUPLICATE_ROW: 1},
        "deliberate_drop_count": 38,
    }
    assert Counter(drop["reason"] for drop in run["drop_reasons"]) == {DROP_OTHER_CATEGORY: 37, DROP_DUPLICATE_ROW: 1}


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    ("html", "entries", "reason"),
    [
        (PAGE.replace("Criticism", "Essays"), ENTRIES, "page_category_heading_missing"),
        (PAGE, [book for book in ENTRIES if book["candidate_category"] == "Poetry"], "page_category_no_grounded_entry"),
    ],
)
def test_a_refused_page_or_extraction_fails_the_source_by_name(
    tmp_path: Path, method: str, html: str, entries: list[dict[str, Any]], reason: str
) -> None:
    result = _collect(tmp_path, html, entries, method)

    (run,) = result.source_runs
    assert run["status"] == "failed"
    assert run["debug_metadata"]["safe_failure_status"] == reason
    assert result.source_mentions == []


def test_an_empty_extraction_of_a_page_with_books_is_refused(tmp_path: Path) -> None:
    result = _collect(tmp_path, PAGE, [], "codex-extraction-replay")

    assert result.source_runs[0]["status"] == "failed"
    item = {"source_name": NBCC, "source_url": URL, "source_metadata": {"page_category_allowlist": HEADINGS}}
    assert capture_has_listing_rows(item, {"html": PAGE})


def test_the_capture_stage_refuses_a_page_without_a_declared_heading() -> None:
    page = {"source_page": URL, "html": PAGE}

    assert _validate_page_shape(_source(*HEADINGS), page, "2026-11-29") == ""
    assert "page_category_heading_missing" in _validate_page_shape(_source("Memoir"), page, "2026-11-29")


def test_the_other_categories_do_not_sink_a_list_the_gate_shortened(tmp_path: Path) -> None:
    """One row the gate refused counts against the 41 rows of the list, not against all 79 of the page."""
    refused = [{"title": "Broken", "evidence_url": URL, "reason": "unverifiable_evidence_urls"}]

    result = _collect(tmp_path, PAGE, ENTRIES, "codex-extraction-replay", validation_dropped_entries=refused)

    (run,) = result.source_runs
    assert run["status"] == "collected"
    assert run["debug_metadata"]["partial_list"] == {"kept_rows": 40, "extracted_rows": 41}


def test_a_list_that_lost_its_own_rows_is_still_refused(tmp_path: Path) -> None:
    refused = [{"title": f"Broken {n}", "evidence_url": URL, "reason": "missing_required_fields"} for n in range(11)]

    result = _collect(tmp_path, PAGE, ENTRIES, "codex-extraction-replay", validation_dropped_entries=refused)

    assert result.source_runs[0]["debug_metadata"]["safe_failure_status"] == "partial_list_below_threshold"


# --- the artifact gate -----------------------------------------------------

BAD_URL = "https://www.bookcritics.org/not-on-the-page/"


def _gate(tmp_path: Path, entries: list[dict[str, Any]]) -> tuple[Any, dict[str, Any]]:
    """The gate's verdict on an extraction of the real page, and the artifact as the gate publishes it."""
    capture_path, artifact_path = tmp_path / "capture.json", tmp_path / "artifact.json"
    capture = {"source_name": "Prize", "source_url": URL, "source_page": URL, "html": PAGE}
    capture_path.write_text(json.dumps(capture), encoding="utf-8")
    identity = {
        "source_name": "Prize",
        "source_url": URL,
        "operation_id": "op",
        "capture_sha256": hashlib.sha256(capture_path.read_bytes()).hexdigest(),
    }
    artifact_path.write_text(json.dumps({**identity, "entries": entries}), encoding="utf-8")
    item = {**identity, "source_metadata": portable_source_metadata(_source(*HEADINGS))}
    validation = validate_extraction_artifact(artifact_path, item, capture_path)
    publish_partial_artifact(artifact_path, validation)
    return validation, json.loads(artifact_path.read_text(encoding="utf-8"))


OUTSIDE = [
    book["title"]
    for book, reason in filter_mentions(ENTRIES, PAGE, _source(*HEADINGS))[1]
    if reason == DROP_OTHER_CATEGORY
]


def _with_lost(entries: list[dict[str, Any]], titles: list[str], **broken: Any) -> list[dict[str, Any]]:
    return [{**book, **(broken or {"evidence_url": BAD_URL})} if book["title"] in titles else book for book in entries]


def _eligible() -> list[str]:
    kept, _dropped = filter_mentions(ENTRIES, PAGE, _source(*HEADINGS))
    # Books the page lists once, so a title names one entry.
    counts = Counter(book["title"] for book in ENTRIES)
    return [book["title"] for book in kept if counts[book["title"]] == 1]


@pytest.mark.parametrize("broken", [{"evidence_url": BAD_URL}, {"source_url": ""}, {"evidence_url": ""}])
def test_refused_rows_of_other_categories_do_not_sink_a_complete_list(tmp_path: Path, broken: dict[str, str]) -> None:
    validation, artifact = _gate(tmp_path, _with_lost(ENTRIES, OUTSIDE, **broken))

    assert validation.valid
    assert {row["reason"] for row in validation.dropped_rows} <= {DROP_OTHER_CATEGORY}
    run = _collect(tmp_path, PAGE, artifact.pop("entries"), "codex-extraction-replay", **artifact)
    (record,) = run.source_runs
    assert record["status"] == "collected"
    assert Counter(mention["candidate_category"] for mention in run.source_mentions) == dict.fromkeys(HEADINGS, 10)
    assert "partial_list" not in record["debug_metadata"]
    assert record["debug_metadata"]["page_category"]["drop_counts"] == {DROP_OTHER_CATEGORY: 37, DROP_DUPLICATE_ROW: 1}
    assert row_count_departures(run.source_runs, {}, "2026-11-29") == []


@pytest.mark.parametrize("outside_refused", [False, True])
def test_the_gate_judges_the_declared_rows_alone(tmp_path: Path, outside_refused: bool) -> None:
    """The 40 declared books and one second entry: 8 lost rows of 41 pass, 9 do not, whatever the other categories do."""
    entries = _with_lost(ENTRIES, OUTSIDE) if outside_refused else ENTRIES

    accepted, _artifact = _gate(tmp_path, _with_lost(entries, _eligible()[:8]))
    refused, _artifact = _gate(tmp_path, _with_lost(entries, _eligible()[:9]))

    assert accepted.valid
    assert (refused.valid, refused.diagnostic_class) == (False, "unverifiable_provenance")


def test_rows_no_category_states_still_count_at_the_gate(tmp_path: Path) -> None:
    misread = [{**_book(f"Nowhere {n}", "No One"), "evidence_url": BAD_URL} for n in range(11)]

    assert not _gate(tmp_path, [*ENTRIES, *misread])[0].valid


def test_an_extraction_of_refused_other_categories_alone_is_refused_at_the_gate(tmp_path: Path) -> None:
    others = [book for book in ENTRIES if book["title"] in OUTSIDE]

    assert not _gate(tmp_path, _with_lost(others, OUTSIDE))[0].valid


def test_refused_other_categories_do_not_turn_on_the_gate_count_of_missing_fields(tmp_path: Path) -> None:
    """Missing fields alone are the collector's to drop; a refused row of another category does not change that."""
    entries = _with_lost(ENTRIES, _eligible()[:9], evidence_note="")

    assert _gate(tmp_path, entries)[0].valid
    assert _gate(tmp_path, _with_lost(entries, OUTSIDE))[0].valid


def test_the_collector_counts_a_partial_list_by_its_declared_rows(tmp_path: Path) -> None:
    validation, artifact = _gate(tmp_path, _with_lost(_with_lost(ENTRIES, OUTSIDE), _eligible()[:2]))
    assert validation.valid
    config = _source(*HEADINGS, extraction_method="codex-extraction-replay")
    mentions, _drops = collected_mentions(
        {"source_page": URL, "html": PAGE, "reference_date": "2026-11-29"},
        artifact,
        config,
        config_path=tmp_path / "config.json",
    )
    assert len(mentions) == 38

    run = _collect(tmp_path, PAGE, artifact.pop("entries"), "codex-extraction-replay", **artifact)

    assert run.source_runs[0]["debug_metadata"]["partial_list"] == {"kept_rows": 38, "extracted_rows": 40}


@pytest.mark.parametrize("broken", [{"evidence_url": BAD_URL}, {"evidence_note": ""}])
def test_other_categories_the_collector_refuses_are_no_lost_rows(tmp_path: Path, broken: dict[str, str]) -> None:
    result = _collect(tmp_path, PAGE, _with_lost(ENTRIES, OUTSIDE, **broken), "codex-extraction-replay")

    assert result.source_runs[0]["debug_metadata"]["page_category"]["deliberate_drop_count"] == 38
    assert row_count_departures(result.source_runs, {}, "2026-11-29") == []


def _departures(tmp_path: Path, entries: list[dict[str, Any]], *earlier: int) -> list[str]:
    result = _collect(tmp_path, PAGE, entries, "codex-extraction-replay")
    history = {
        "Prize": [{"run_date": f"2026-10-{day:02d}", "valid_rows": rows} for day, rows in enumerate(earlier, start=1)]
    }
    return [departure.rule for departure in row_count_departures(result.source_runs, history, "2026-11-29")]


def test_the_dropped_rows_warning_counts_lost_books_and_not_other_categories(tmp_path: Path) -> None:
    winners = [
        book for book in ENTRIES if book["signal_strength"] == "winner" and book["candidate_category"] != "Poetry"
    ]
    others = [book for book in ENTRIES if book["candidate_category"] not in HEADINGS]
    assert _departures(tmp_path, winners + others) == []

    misread = [
        {**book, "title": f"{book['title']} misread"} for book in ENTRIES if book["candidate_category"] in HEADINGS
    ]
    assert _departures(tmp_path, [*winners, *misread]) == ["dropped_rows"]


def test_an_extraction_that_lost_most_of_the_list_is_still_flagged(tmp_path: Path) -> None:
    short = [book for book in ENTRIES if book["signal_strength"] == "winner"]

    assert _departures(tmp_path, short, 40, 39, 40) == ["varying_list"]
    assert _departures(tmp_path, ENTRIES, 40, 39, 40) == []


def test_a_list_collected_before_the_declaration_is_carried_without_the_other_categories(tmp_path: Path) -> None:
    """A not-due night carries the last list; the page is not there to check, so its stored categories are."""
    source = _source(*HEADINGS, check_frequency="annual")
    entry = not_due_source_entry(source, date(2026, 12, 1), "sunday")
    assert entry[NOT_DUE_FIELD] is True
    recorded = [{**book, "source_name": "Prize", "source_check_date": "2026-11-29"} for book in ENTRIES]
    collection = SourceCollection(tmp_path / "config.json", tmp_path / "out", "2026-12-01")

    def carried(source_entry: dict[str, Any]) -> list[dict[str, Any]]:
        lists = {"Prize": {"collected_on": "2026-11-29", "mentions": recorded}}
        return collection.collect_on_schedule([source_entry], lists).source_mentions

    assert Counter(book["candidate_category"] for book in carried(entry)) == dict.fromkeys(HEADINGS, 10)
    undeclared = {key: value for key, value in entry.items() if key != "page_category_allowlist"}
    assert len(carried(undeclared)) == 78


# --- feasibility -----------------------------------------------------------


def _verdict(html: str, *headings: str, declared: bool = True) -> Any:
    source = _source(*headings)
    if not declared:
        del source["page_category_allowlist"]
    evidence = CapturedSourceEvidence(source_url=URL, html=html, head_status=200, get_status=200, resolved_url=URL)
    return evaluate_source_feasibility(source, evidence)


def test_feasibility_holds_a_page_to_the_declared_categories() -> None:
    assert _verdict(PAGE, *HEADINGS).reason_code == "unlinked_entries"
    missing = _verdict(PAGE, "Memoir")
    assert (missing.accepted, missing.reason_code) == (False, "page_category_heading_missing")


def _linked(category: str, *names: str) -> str:
    rows = "".join(f'<li><h4>By {n} Writer</h4><a href="/book/{n}">The {n} Book</a></li>' for n in names)
    return f"<ul><li><h3>{category}</h3><ul>{rows}</ul></li></ul>"


def test_feasibility_counts_only_the_rows_of_the_declared_categories() -> None:
    html = (
        "<h1>Prize</h1>" + _linked("Nonfiction", "Ann", "Bo", "Cy", "Di", "Ed") + _linked("Poetry", "Fay", "Gus", "Hal")
    )
    declared, undeclared = _verdict(html), _verdict(html, declared=False)

    assert (declared.accepted, declared.bounded_entry_count) == (True, 5)
    assert (undeclared.accepted, undeclared.bounded_entry_count) == (True, 8)
    assert declared.samples and {sample.title for sample in declared.samples} <= {
        f"The {name} Book" for name in ("Ann", "Bo", "Cy", "Di", "Ed")
    }


def test_feasibility_refuses_a_page_whose_only_links_stand_under_undeclared_categories() -> None:
    html = "<h1>Prize</h1>" + _section("Nonfiction", _row("Ann Writer", "The Ann Book")) + _linked("Poetry", "Fay")
    declared = _verdict(html)

    assert _verdict(html, declared=False).accepted
    assert (declared.accepted, declared.outcome, declared.reason_code) == (False, "reject", "unlinked_entries")
    assert declared.reason == "no linked entry stands under a declared category heading"
    assert declared.samples == ()


def test_feasibility_finds_the_declared_links_behind_those_of_other_categories() -> None:
    poetry = _linked("Poetry", "Fay", "Gus", "Hal", "Ida")
    verdict = _verdict("<h1>Prize</h1>" + poetry + _linked("Nonfiction", "Ann", "Bo", "Cy", "Di"))

    assert (verdict.accepted, verdict.bounded_entry_count) == (True, 4)
    assert [sample.title for sample in verdict.samples] == ["The Ann Book", "The Bo Book", "The Cy Book"]

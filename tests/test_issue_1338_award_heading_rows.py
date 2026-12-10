"""Issue #1338: an award list whose rows are the article's own headings.

Smithsonian's "The Ten Best Science Books of 2026" sets each book as a heading,
``<h2><em>Title</em> by Author</h2>``, followed by review prose and a shop box.
The rows-container variant (#1279) reads such a page with ``award_row_selector``
``h2`` (or ``h3``): a heading is a row only as a direct child of the declared
container, and only the heading's own text is read.

The page below keeps the article's structure with placeholder prose, not the
article's text.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from autoscout.award_list import REASON_ROW_COUNT
from autoscout.award_list import AwardListError
from autoscout.award_list import award_page
from autoscout.award_list import page_declaration_error
from autoscout.award_list import render_replay_html
from autoscout.capture_sanitization import sanitize_captured_html
from autoscout.source_feasibility import OUTCOME_ACCEPT
from autoscout.source_feasibility import CapturedSourceEvidence
from autoscout.source_feasibility import evaluate_source_feasibility

URL = "https://www.smithsonianmag.com/science-nature/the-ten-best-science-books-of-2026-180989935/"
HEADING = "The Ten Best Science Books of 2026"
REFERENCE_DATE = date(2026, 12, 6)

ROWS = (
    ("When Trees Testify: Science, Wisdom, History and America’s Black Botanical Legacy", "Beronda L. Montgomery"),
    ("Lost in Curiosity: Field Notes From Scientists’ Adventures Into the Unknown", "Roberta Kwok"),
    ("The Echoing Universe: How Radio Astronomy Helps Us See the Invisible Cosmos", "Emma Chapman"),
    ("Salt Lakes: An Unnatural History", "Caroline Tracey"),
    ("The Dark Frontier: Unlocking the Secrets of the Deep Sea", "Jeffrey Marlow"),
    ("The Vanishing Family: Love, Fate and the Quest to End Dementia", "Robert Kolker"),
    ("Romp! A Journey Through the Natural History of Otters and Why They Matter", "Heide Island"),
    ("Bad Influence: How the Internet Hijacked Our Health", "Deborah Cohen"),
    (
        "The Butterfly Season: What 64 Butterflies Taught Me About Nature’s Great Mysteries and the Meaning of Life",
        "Lea Korsgaard",
    ),
    ("Body Weather: Notes on Chronic Illness in the Anthropocene", "Lorraine Boissoneault"),
)

DECLARATION: dict[str, Any] = {
    "contract_family": "award-list",
    "award_year": 2026,
    "award_rows_container": ".articleWrap",
    "award_row_selector": "h2",
    "award_row_format": "{title} by {author}",
    "award_expected_row_count": 10,
}


def _heading(title: str, author: str, *, tag: str = "h2", last: bool = False) -> str:
    # The page's last heading sets the byline inside the emphasis with the title.
    inner = f"<em>{title} by {author}</em>" if last else f"<em>{title}</em> by {author}"
    return f"<{tag}>{inner}</{tag}>"


def _entry(title: str, author: str, *, tag: str = "h2", last: bool = False) -> str:
    return (
        f"{_heading(title, author, tag=tag, last=last)}\n"
        "<p>Placeholder review paragraph, as told by a staff reviewer.</p>\n"
        '<div class="binding-box"><div class="amazon-associated-product"><div class="column">'
        f'<h3 class="headline"><a href="https://www.amazon.com/dp/0000000000">{title}</a></h3>'
        '<p class="associated-caption">Placeholder caption.</p></div></div></div>\n'
    )


def _page(*, tag: str = "h2", rows: tuple[tuple[str, str], ...] = ROWS, extra: str = "") -> str:
    entries = "".join(
        _entry(title, author, tag=tag, last=index == len(rows) - 1) for index, (title, author) in enumerate(rows)
    )
    return (
        '<!doctype html><html><body class="article-template">\n'
        '<div id="main-content"><article class="main-content article science-nature">'
        '<div class="article-columns"><div class="articleLeft"><div class="articleWrap">\n'
        f'<header class="article-header"><h1 class="headline">{HEADING}</h1>'
        '<h2 class="tagline article-tagline">Placeholder tagline by the editors</h2></header>\n'
        "<p>Placeholder introduction.</p>\n"
        f"{entries}{extra}"
        "</div></div></div></article></div>\n"
        "<h3>You Might Also Like</h3>\n"
        "</body></html>\n"
    )


def _source(**overrides: Any) -> dict[str, Any]:
    return {"url": URL, "check_frequency": "annual", **DECLARATION, **overrides}


def _rows(html: str, **overrides: Any) -> list[tuple[str, str]]:
    page = award_page(html, _source(**overrides), reference_date=REFERENCE_DATE)
    return [(row.title, row.author) for row in page.rows]


def _refusal(html: str, **overrides: Any) -> AwardListError:
    with pytest.raises(AwardListError) as refused:
        award_page(html, _source(**overrides), reference_date=REFERENCE_DATE)
    return refused.value


def test_the_ten_headings_are_the_rows_and_the_header_tagline_is_not() -> None:
    assert _rows(_page()) == list(ROWS)


def test_a_byline_inside_the_emphasis_is_read_as_the_author() -> None:
    page = award_page(_page(), _source(), reference_date=REFERENCE_DATE)

    last = page.rows[-1]
    assert (last.title, last.author) == ROWS[-1]


def test_a_heading_row_reads_only_its_own_text_never_the_prose_after_it() -> None:
    page = award_page(_page(), _source(), reference_date=REFERENCE_DATE)

    assert [row.text for row in page.rows] == [f"{title} by {author}" for title, author in ROWS]


def test_a_heading_row_count_other_than_the_declared_one_is_refused_by_name() -> None:
    refusal = _refusal(_page(rows=ROWS[:9]))

    assert refusal.reason_code == REASON_ROW_COUNT
    assert "exposes 9 rows; expected exactly 10" in str(refusal)


def test_a_heading_below_a_child_of_the_container_is_not_a_row() -> None:
    nested = '<div class="related"><h2><em>Another Book</em> by Someone Else</h2></div>'

    assert _rows(_page(extra=nested)) == list(ROWS)


def test_a_third_level_heading_row_is_read_the_same_way() -> None:
    # The shop boxes' h3 headlines sit below a child of the container, so they are not rows.
    assert _rows(_page(tag="h3"), award_row_selector="h3") == list(ROWS)


def test_a_heading_row_needs_a_rows_container() -> None:
    error = page_declaration_error(
        {**DECLARATION, "award_rows_container": "", "award_category_heading": "Best Science Books"}
    )

    assert error == "award_row_selector h2 requires award_rows_container"


def test_a_paragraph_row_inside_a_container_is_still_read_at_any_depth() -> None:
    # Only a heading row must be a direct child; the existing row elements are unchanged.
    html = (
        '<html><body><h1>Book Prize 2026</h1><div class="list"><section>'
        "<p>Book One by Writer One</p><p>Book Two by Writer Two</p></section></div></body></html>"
    )

    assert _rows(html, award_row_selector="p", award_rows_container=".list", award_expected_row_count=2) == [
        ("Book One", "Writer One"),
        ("Book Two", "Writer Two"),
    ]


def test_the_replay_page_keeps_the_heading_rows_and_no_prose() -> None:
    replay = sanitize_captured_html(render_replay_html(_page(), _source(), HEADING))

    assert "Placeholder" not in replay
    assert "amazon" not in replay
    assert _rows(replay) == list(ROWS)


def test_the_page_is_accepted_with_the_article_as_every_evidence_url() -> None:
    evidence = CapturedSourceEvidence(
        source_url=URL,
        resolved_url=URL,
        head_status=403,
        get_status=200,
        html=_page(),
        source_page=URL,
        reference_date=REFERENCE_DATE,
    )

    verdict = evaluate_source_feasibility(_source(), evidence)

    assert verdict.outcome == OUTCOME_ACCEPT
    assert verdict.bounded_entry_count == 10
    assert {sample.url for sample in verdict.samples} == {URL}


# A heading row the page never closes (review round 1) --------------------------------------

_RUN_ON = "<h2><em>Unclosed Book</em> by Jane Smith<h3>Shop now</h3>\n<p>Placeholder prose after it.</p>\n"


def test_a_heading_row_without_its_end_tag_ends_at_the_next_heading() -> None:
    # A browser closes the open h2 at the h3; the h3's text is not the author's.
    rows = (*ROWS[:9], ("Unclosed Book", "Jane Smith"))
    html = _page(rows=ROWS[:9], extra=_RUN_ON)

    assert _rows(html) == list(rows)
    assert "Shop now" not in sanitize_captured_html(render_replay_html(html, _source(), HEADING))


def test_a_heading_row_without_its_end_tag_ends_at_the_container_end() -> None:
    page = _page(rows=ROWS[:9], extra="<h2><em>Last Book</em> by Jane Smith\n")

    assert _rows(page) == [*ROWS[:9], ("Last Book", "Jane Smith")]


def test_a_next_heading_row_without_its_end_tag_is_a_row_of_its_own() -> None:
    # Two row headings in a row, the first unclosed: each is its own row, as a browser reads them.
    html = _page(rows=ROWS[:8], extra="<h2><em>Book Nine</em> by Writer Nine<h2><em>Book Ten</em> by Writer Ten</h2>\n")

    assert _rows(html) == [*ROWS[:8], ("Book Nine", "Writer Nine"), ("Book Ten", "Writer Ten")]


def test_well_formed_heading_rows_and_their_replay_are_unchanged_by_the_heading_close() -> None:
    replay = sanitize_captured_html(render_replay_html(_page(), _source(), HEADING))

    assert _rows(_page()) == list(ROWS)
    assert _rows(replay) == list(ROWS)
    assert [row.text for row in award_page(replay, _source(), reference_date=REFERENCE_DATE).rows] == [
        f"{title} by {author}" for title, author in ROWS
    ]


# An unclosed heading row followed by block content (review round 2) -------------------------


@pytest.mark.parametrize(
    "block",
    [
        "<p>A short review.</p>",
        '<div class="review">A short review.</div>',
        "<blockquote>A short review.</blockquote>",
        "<ul><li>A short review.</li></ul>",
    ],
)
def test_an_unclosed_heading_row_ends_at_the_block_after_it(block: str) -> None:
    html = _page(rows=ROWS[:9], extra=f"<h2><em>Unclosed Book</em> by Jane Doe{block}\n")
    replay = sanitize_captured_html(render_replay_html(html, _source(), HEADING))

    assert _rows(html) == [*ROWS[:9], ("Unclosed Book", "Jane Doe")]
    assert "short review" not in replay
    assert _rows(replay) == [*ROWS[:9], ("Unclosed Book", "Jane Doe")]


def test_an_unclosed_heading_row_ends_at_a_block_inside_its_emphasis() -> None:
    html = _page(rows=ROWS[:9], extra="<h2><em>Unclosed Book</em> by <em>Jane Doe<p>A short review.</p>\n")

    assert _rows(html) == [*ROWS[:9], ("Unclosed Book", "Jane Doe")]


# Closing follows the open elements, not whether a row is open (review round 2) --------------


def test_a_heading_inside_a_template_in_a_row_does_not_end_the_row() -> None:
    # A template's content is never rendered, so its heading neither shows nor closes anything.
    row = "<h2><em>Template Book</em><template><h2>Inert</h2><p>Inert.</p></template> by Jane Doe</h2>\n"
    html = _page(rows=ROWS[:9], extra=row)

    assert _rows(html) == [*ROWS[:9], ("Template Book", "Jane Doe")]


def test_a_hidden_heading_without_its_end_tag_ends_at_the_next_heading() -> None:
    # A browser closes the hidden h2 at the next h2; left open, it would hide every row after it.
    hidden = "<h2 hidden><em>Withdrawn Book</em> by Someone Else\n"
    page = _page()
    first_row = page.index(_heading(*ROWS[0]))
    html = f"{page[:first_row]}{hidden}{page[first_row:]}"

    assert _rows(html) == list(ROWS)


# The year is read from the article's own heading (review round 2) ---------------------------


def _configured_source() -> dict[str, Any]:
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    portfolio = json.loads((root / "configs" / "current-weekly-portfolio.json").read_text(encoding="utf-8"))
    (source,) = [
        source for source in portfolio["sources"] if source["name"] == "Smithsonian Ten Best Science Books 2026"
    ]
    return {key: value for key, value in source.items() if not key.startswith("helper_metadata")}


def test_a_newer_year_in_a_shop_box_title_does_not_change_the_configured_year() -> None:
    source = _configured_source()
    shop_title = f'amazon.com/dp/0000000000">{ROWS[0][0]}</a>'
    html = _page().replace(shop_title, 'amazon.com/dp/0000000000">The Best American Science Writing 2027</a>', 1)
    assert "Writing 2027" in html

    page = award_page(html, source, reference_date=REFERENCE_DATE)
    replay = sanitize_captured_html(render_replay_html(html, source, HEADING))

    assert [(row.title, row.author) for row in page.rows] == list(ROWS)
    assert "2027" not in replay
    assert [(row.title, row.author) for row in award_page(replay, source, reference_date=REFERENCE_DATE).rows] == list(
        ROWS
    )


def test_the_replay_fixture_reads_under_the_configured_year_element() -> None:
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    fixture = root / "data" / "current-weekly-pilot" / "codex-capture-smithsonian-best-science-2026-200b91a3.json"
    html = json.loads(fixture.read_text(encoding="utf-8"))["html"]

    page = award_page(html, _configured_source(), reference_date=REFERENCE_DATE)

    assert [(row.title, row.author) for row in page.rows] == list(ROWS)


# A heading row ends at any start tag that is not phrasing content (review round 3) ----------


@pytest.mark.parametrize(
    "boundary",
    ["<search>A short review.</search>", "<book-review>A short review.</book-review>"],
)
def test_an_unclosed_heading_row_ends_at_any_tag_that_is_not_phrasing(boundary: str) -> None:
    html = _page(rows=ROWS[:9], extra=f"<h2><em>Unclosed Book</em> by Jane Doe{boundary}\n")
    replay = sanitize_captured_html(render_replay_html(html, _source(), HEADING))

    assert _rows(html) == [*ROWS[:9], ("Unclosed Book", "Jane Doe")]
    assert "short review" not in replay
    assert _rows(replay) == [*ROWS[:9], ("Unclosed Book", "Jane Doe")]


def test_phrasing_markup_inside_a_heading_row_keeps_the_row_whole() -> None:
    row = (
        "<h2><em>Phrased <b>Book</b></em><br> by <a href='/a'><span>Jane</span> <abbr>Q.</abbr> "
        "<small>Doe</small></a><wbr><time></time></h2>\n"
    )

    assert _rows(_page(rows=ROWS[:9], extra=row)) == [*ROWS[:9], ("Phrased Book", "Jane Q. Doe")]

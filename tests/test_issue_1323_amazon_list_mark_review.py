"""The Amazon List Mark on the review (#1323, parent #1317).

Every assertion is made on the rendered review of the offline fixture weekly
run of #1322 (its clock on 2026-07-13): the HTML review, the Markdown review,
the editor CSV and the review cards a remote client reads. The marks come
either from the #1322 stage over a history built as #1322 builds it, or from
Candidate History seeded with hand-written marks before a run without the
stage.
"""

from __future__ import annotations

import csv
import io
import json
import re
from html import escape
from html import unescape
from pathlib import Path
from typing import Any

from test_issue_1322_amazon_list_mark import DECIDED_KEY
from test_issue_1322_amazon_list_mark import NO_ISBN_KEY
from test_issue_1322_amazon_list_mark import UNLISTED_KEY
from test_issue_1322_amazon_list_mark import _out
from test_issue_1322_amazon_list_mark import _record
from test_issue_1322_amazon_list_mark import _run
from test_issue_1322_amazon_list_mark import _seeded_history
from test_issue_1322_amazon_list_mark import _stage

from autoscout.amazon_list_presentation import CSV_COLUMN
from autoscout.amazon_list_presentation import DETAIL_LABEL
from autoscout.amazon_list_stage import AMAZON_LISTS_FIELD
from autoscout.review_cards import CARD_FIELDS
from autoscout.review_cards import CardQuery
from autoscout.review_cards import read_cards
from autoscout.review_cards import snapshot_path
from autoscout.weekly_workflow import WorkflowOutcome

NBSP = " "


# --- Rendering a run ----------------------------------------------------------------------


def _review(tmp_path: Path, *, stage: bool, seed: list[dict[str, Any]]) -> dict[str, Any]:
    """The offline fixture run, with or without the #1322 stage, and the four outputs it rendered."""
    state_dir, result = _run(tmp_path, stage=_stage(tmp_path) if stage else None, seed=seed)
    assert result.outcome is WorkflowOutcome.COMPLETED_NO_ATTENTION
    out = _out(state_dir)
    return {
        "state_dir": state_dir,
        "html": (out / "weekly-review.html").read_text(encoding="utf-8"),
        "markdown": (out / "weekly-review.md").read_text(encoding="utf-8"),
        "csv": (out / "editor-facing.csv").read_text(encoding="utf-8"),
        "cards": json.loads(snapshot_path(state_dir).read_text(encoding="utf-8"))["cards"],
    }


def _html_cards(html: str, title: str) -> list[str]:
    """Every HTML card of the book titled *title* (a book may have a copy in another tab)."""
    cards = re.findall(r'<details class="cand[^"]*"[^>]*>.*?</details>', html, flags=re.S)
    found = [card for card in cards if f'<span class="title">{escape(title)}</span>' in card]
    assert found, title
    return found


def _html_lines(html: str, title: str) -> list[str] | None:
    """The mark's lines of the book's HTML card, as the editor reads them; ``None`` without the line."""
    values = {
        match
        for card in _html_cards(html, title)
        for match in re.findall(rf"<dt>{DETAIL_LABEL}</dt><dd>(.*?)</dd>", card, flags=re.S)
    }
    if not values:
        return None
    (value,) = values
    return [unescape(line) for line in value.split("<br>")]


def _csv_rows(text: str) -> tuple[list[str], dict[str, dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(text, newline=""))
    rows = {row["Title"]: row for row in reader}
    return list(reader.fieldnames or []), rows


def _markdown_table(markdown: str) -> tuple[list[str], dict[str, list[str]]]:
    """The candidate table's header and its rows by title (cells as written)."""
    lines = markdown.split("\n")
    start = next(index for index, line in enumerate(lines) if line.startswith("| # | ID | Название"))
    header = [cell.strip() for cell in lines[start].strip("|").split(" | ")]
    rows: dict[str, list[str]] = {}
    for line in lines[start + 2 :]:
        if not line.startswith("|"):
            break
        cells = [cell.strip() for cell in line.strip().removeprefix("| ").removesuffix(" |").split(" | ")]
        rows[cells[header.index("Название")]] = cells
    return header, rows


def _markdown_cell(markdown: str, title: str) -> str | None:
    """The book's Amazon cell of the Markdown table as written; ``None`` without the column."""
    header, rows = _markdown_table(markdown)
    if DETAIL_LABEL not in header:
        return None
    return rows[title][header.index(DETAIL_LABEL)]


def _markdown_lines(markdown: str, title: str) -> list[str] | None:
    """The mark's lines of the book's Markdown row, as a Markdown preview shows them."""
    cell = _markdown_cell(markdown, title)
    if cell is None:
        return None
    return [unescape(re.sub(r"\\(.)", r"\1", line)) for line in cell.split("<br>")] if cell else []


def _card(review: dict[str, Any], title: str) -> dict[str, Any]:
    (card,) = [card for card in review["cards"] if card["title"] == title]
    return card


def _lines_everywhere(review: dict[str, Any], title: str) -> list[str]:
    """The book's lines, asserted to be the same in the HTML card, the Markdown row, the CSV cell and its card."""
    lines = _card(review, title)["amazon_lists"]
    assert _html_lines(review["html"], title) == lines
    assert _markdown_lines(review["markdown"], title) == lines
    assert _csv_rows(review["csv"])[1][title][CSV_COLUMN] == "\n".join(lines)
    return lines


# --- Hand-written marks -------------------------------------------------------------------


def _position(list_id: str, name: str, rank: int, day: str) -> dict[str, Any]:
    return {
        "list_id": list_id,
        "category_number": 1,
        "display_name": name,
        "identifier": "B000000000",
        "snapshot_date": day,
        "rank": rank,
        "previous_snapshot_date": None,
        "previous_rank": None,
        "first_seen": day,
        "weeks_on_list": 1,
    }


def _entry(
    marketplace: str = "amazon.com",
    *,
    rating: str | None = "4.6",
    count: int | None = 12345,
    rating_date: str | None = "2026-07-08",
    last_seen: str = "2026-07-08",
    positions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "marketplace": marketplace,
        "identifier": "B000000000",
        "rating": rating,
        "ratings_count": count,
        "rating_date": rating_date,
        "last_seen": last_seen,
        "positions": [_position("a", "Biographies & Memoirs", 32, "2026-07-08")] if positions is None else positions,
    }


def _marked(title: str, *entries: dict[str, Any]) -> dict[str, Any]:
    return _record(f"{title.lower()}|some author", **{AMAZON_LISTS_FIELD: list(entries)})


def _seeded_review(tmp_path: Path, *books: dict[str, Any]) -> dict[str, Any]:
    return _review(tmp_path, stage=False, seed=[*books, _record("plain book|some author")])


# --- The mark on every output -------------------------------------------------------------


def test_a_marked_book_shows_one_line_in_the_html_markdown_csv_and_cards(tmp_path: Path) -> None:
    review = _seeded_review(tmp_path, _marked("One Site", _entry()))

    assert _lines_everywhere(review, "One Site") == [
        f"Amazon.com: 4,6 · 12{NBSP}345 оценок · № 32 в Biographies & Memoirs, 8 июля"
    ]
    assert f"<dt>{DETAIL_LABEL}</dt>" in review["html"]
    assert review["markdown"].count(DETAIL_LABEL) == 1


def test_the_site_name_is_read_from_the_entry(tmp_path: Path) -> None:
    review = _seeded_review(
        tmp_path,
        _marked(
            "German",
            _entry("amazon.de", rating="4.4", count=120, positions=[_position("b", "Biografien", 4, "2026-07-08")]),
        ),
    )

    assert _lines_everywhere(review, "German") == ["Amazon.de: 4,4 · 120 оценок · № 4 в Biografien, 8 июля"]


def test_two_sites_render_two_lines_in_the_marks_order_and_share_no_value(tmp_path: Path) -> None:
    review = _review(tmp_path, stage=True, seed=_seeded_history())

    com, de = _lines_everywhere(review, "Test Book")
    assert com == (
        f"Amazon.com: 4,6 · 5{NBSP}075 оценок · № 3 в Biographies & Memoirs, 8 июля"
        " · № 3 в Biographies & Memoirs, 3 июля"
    )
    assert de == "Amazon.de: 4,4 · 120 оценок · № 4 в Biografien, 9 июля"
    assert not any(value in com for value in ("Amazon.de", "4,4", "120", "Biografien", "9 июля"))
    assert not any(value in de for value in ("Amazon.com", "4,6", f"5{NBSP}075", "Biographies", "8 июля", "3 июля"))


def test_the_ratings_count_is_written_the_russian_way(tmp_path: Path) -> None:
    counts = {"One": 1, "Two": 2, "Five": 5, "Twenty One": 21, "Many": 12345, "Eleven": 11, "Twelve": 1234567}
    review = _seeded_review(
        tmp_path, *(_marked(title, _entry(rating=None, count=count)) for title, count in counts.items())
    )

    texts = {title: _lines_everywhere(review, title)[0].split(" · ")[0] for title in counts}
    assert texts == {
        "One": "Amazon.com: 1 оценка",
        "Two": "Amazon.com: 2 оценки",
        "Five": "Amazon.com: 5 оценок",
        "Twenty One": "Amazon.com: 21 оценка",
        "Many": f"Amazon.com: 12{NBSP}345 оценок",
        "Eleven": "Amazon.com: 11 оценок",
        "Twelve": f"Amazon.com: 1{NBSP}234{NBSP}567 оценок",
    }


def test_the_rating_date_is_shown_only_when_it_is_none_of_the_positions_dates(tmp_path: Path) -> None:
    two_lists = [
        _position("a", "History", 5, "2026-07-08"),
        _position("b", "Science", 9, "2026-07-03"),
    ]
    review = _seeded_review(
        tmp_path,
        _marked("Same Day", _entry(rating_date="2026-07-03", positions=two_lists)),
        _marked("Other Day", _entry(rating_date="2026-07-01", positions=two_lists)),
    )

    positions = "№ 5 в History, 8 июля · № 9 в Science, 3 июля"
    assert _lines_everywhere(review, "Same Day") == [f"Amazon.com: 4,6 · 12{NBSP}345 оценок · {positions}"]
    assert _lines_everywhere(review, "Other Day") == [f"Amazon.com: 4,6 · 12{NBSP}345 оценок (на 1 июля) · {positions}"]


def test_an_entry_without_a_rating_or_a_count_leaves_that_part_out(tmp_path: Path) -> None:
    review = _seeded_review(
        tmp_path,
        _marked("No Rating", _entry(rating=None, count=None, rating_date=None)),
        _marked("Rating Only", _entry(count=None)),
        _marked("Count Only", _entry(rating=None, count=7)),
    )

    assert _lines_everywhere(review, "No Rating") == ["Amazon.com: № 32 в Biographies & Memoirs, 8 июля"]
    assert _lines_everywhere(review, "Rating Only") == ["Amazon.com: 4,6 · № 32 в Biographies & Memoirs, 8 июля"]
    assert _lines_everywhere(review, "Count Only") == ["Amazon.com: 7 оценок · № 32 в Biographies & Memoirs, 8 июля"]


def test_a_book_on_no_list_of_a_site_any_more_says_until_when_it_was(tmp_path: Path) -> None:
    review = _seeded_review(
        tmp_path,
        _marked("Dropped", _entry(rating_date="2026-06-24", last_seen="2026-06-24", positions=[])),
        _marked("Dropped Earlier Rating", _entry(rating_date="2026-06-10", last_seen="2026-06-24", positions=[])),
        _marked(
            "Dropped Unrated", _entry(rating=None, count=None, rating_date=None, last_seen="2025-12-30", positions=[])
        ),
    )

    assert _lines_everywhere(review, "Dropped") == [
        f"Amazon.com: 4,6 · 12{NBSP}345 оценок · в списках бестселлеров до 24 июня"
    ]
    assert _lines_everywhere(review, "Dropped Earlier Rating") == [
        f"Amazon.com: 4,6 · 12{NBSP}345 оценок (на 10 июня) · в списках бестселлеров до 24 июня"
    ]
    assert _lines_everywhere(review, "Dropped Unrated") == ["Amazon.com: в списках бестселлеров до 30 декабря 2025"]


def test_an_entry_whose_positions_are_all_unusable_never_says_until_when(tmp_path: Path) -> None:
    bad_date = _position("a", "History", 5, "2026-07-08") | {"snapshot_date": "2026-13-01"}
    no_rank = _position("b", "Science", 9, "2026-07-03") | {"rank": None}
    review = _seeded_review(
        tmp_path,
        _marked("Unusable", _entry(rating_date="2026-07-08", last_seen="2026-07-08", positions=[bad_date, no_rank])),
        _marked(
            "Unusable Unrated",
            _entry(rating=None, count=None, rating_date=None, last_seen="2026-07-08", positions=[bad_date]),
        ),
        _marked("One Usable", _entry(positions=[bad_date, _position("c", "Science", 9, "2026-07-03")])),
        _marked("No Positions Field", {key: value for key, value in _entry().items() if key != "positions"}),
    )

    assert _lines_everywhere(review, "Unusable") == [f"Amazon.com: 4,6 · 12{NBSP}345 оценок (на 8 июля)"]
    assert _card(review, "Unusable Unrated")["amazon_lists"] == []
    assert _html_lines(review["html"], "Unusable Unrated") is None
    assert _markdown_lines(review["markdown"], "Unusable Unrated") == []
    assert _lines_everywhere(review, "One Usable") == [
        f"Amazon.com: 4,6 · 12{NBSP}345 оценок (на 8 июля) · № 9 в Science, 3 июля"
    ]
    assert _lines_everywhere(review, "No Positions Field") == [f"Amazon.com: 4,6 · 12{NBSP}345 оценок (на 8 июля)"]


def test_a_category_name_reads_as_plain_text_in_the_markdown_review(tmp_path: Path) -> None:
    name = "*Memoirs* <b>|x|"
    review = _seeded_review(tmp_path, _marked("Markup", _entry(positions=[_position("a", name, 3, "2026-07-08")])))

    assert _lines_everywhere(review, "Markup") == [f"Amazon.com: 4,6 · 12{NBSP}345 оценок · № 3 в {name}, 8 июля"]
    assert _markdown_cell(review["markdown"], "Markup") == (
        f"Amazon.com: 4,6 · 12{NBSP}345 оценок · № 3 в \\*Memoirs\\* &lt;b&gt;&#124;x&#124;, 8 июля"
    )


def test_a_category_name_in_paired_tildes_is_not_struck_through_in_the_markdown_review(tmp_path: Path) -> None:
    name = "~~Memoirs~~"
    review = _seeded_review(tmp_path, _marked("Tildes", _entry(positions=[_position("a", name, 3, "2026-07-08")])))

    assert _lines_everywhere(review, "Tildes") == [f"Amazon.com: 4,6 · 12{NBSP}345 оценок · № 3 в {name}, 8 июля"]
    assert _markdown_cell(review["markdown"], "Tildes") == (
        f"Amazon.com: 4,6 · 12{NBSP}345 оценок · № 3 в \\~\\~Memoirs\\~\\~, 8 июля"
    )


def test_a_stage_mark_with_an_unrated_position_renders_without_an_empty_part(tmp_path: Path) -> None:
    review = _review(tmp_path, stage=True, seed=_seeded_history())

    # The amazon.com entry an earlier run wrote, with no rating, stays as it was; amazon.de's is the stage's.
    assert _lines_everywhere(review, "Kept Book") == [
        "Amazon.com: № 40 в Biographies & Memoirs, 24 июня",
        "Amazon.de: 4,1 · 33 оценки · № 7 в Biografien, 9 июля",
    ]


def test_a_malformed_mark_renders_nothing(tmp_path: Path) -> None:
    review = _seeded_review(
        tmp_path,
        _record("not a list|some author", **{AMAZON_LISTS_FIELD: {"marketplace": "amazon.com"}}),
        _marked(
            "Bad Parts",
            _entry(rating="n/a", count=True, rating_date=None, last_seen="later", positions=[{"rank": "1"}]),
        ),
        _marked("Good Book", _entry()),
    )

    for title in ("Not A List", "Bad Parts"):
        assert _card(review, title)["amazon_lists"] == []
        assert _html_lines(review["html"], title) is None
        assert _markdown_lines(review["markdown"], title) == []
        assert _csv_rows(review["csv"])[1][title][CSV_COLUMN] == ""


# --- A book without a mark ----------------------------------------------------------------


def _unmarked_seed() -> list[dict[str, Any]]:
    """The #1322 seed with no mark written before the run."""
    return [{key: value for key, value in record.items() if key != AMAZON_LISTS_FIELD} for record in _seeded_history()]


def test_a_book_without_a_mark_renders_as_before(tmp_path: Path) -> None:
    marked = _review(tmp_path / "marked", stage=True, seed=_seeded_history())
    plain = _review(tmp_path / "plain", stage=False, seed=_unmarked_seed())
    unmarked = [key.split("|")[0].title() for key in (NO_ISBN_KEY, UNLISTED_KEY, DECIDED_KEY)]

    # A review without any mark has no new line, column or field value.
    assert DETAIL_LABEL not in plain["html"] and DETAIL_LABEL not in plain["markdown"]
    assert CSV_COLUMN not in _csv_rows(plain["csv"])[0]
    assert all(card["amazon_lists"] == [] for card in plain["cards"])

    # In a review with marks, an unmarked book's card is the same, the empty cell of the new column apart.
    marked_header, marked_rows = _markdown_table(marked["markdown"])
    plain_header, plain_rows = _markdown_table(plain["markdown"])
    column = marked_header.index(DETAIL_LABEL)
    assert marked_header[:column] + marked_header[column + 1 :] == plain_header
    marked_fields, marked_csv = _csv_rows(marked["csv"])
    assert [field for field in marked_fields if field != CSV_COLUMN] == _csv_rows(plain["csv"])[0]
    for title in unmarked:
        assert _html_cards(marked["html"], title) == _html_cards(plain["html"], title)
        assert marked_rows[title][column] == ""
        assert marked_rows[title][:column] + marked_rows[title][column + 1 :] == plain_rows[title]
        assert marked_csv[title].pop(CSV_COLUMN) == ""
        assert marked_csv[title] == _csv_rows(plain["csv"])[1][title]
        assert _card(marked, title) == _card(plain, title)


def test_the_line_uses_the_existing_detail_styling_only(tmp_path: Path) -> None:
    marked = _review(tmp_path / "marked", stage=True, seed=_seeded_history())
    plain = _review(tmp_path / "plain", stage=False, seed=_unmarked_seed())

    def styles(html: str) -> list[str]:
        return re.findall(r"<style[^>]*>.*?</style>", html, flags=re.S)

    assert styles(marked["html"]) == styles(plain["html"])
    for card in _html_cards(marked["html"], "Test Book"):
        (value,) = re.findall(rf"<dt>{DETAIL_LABEL}</dt><dd>(.*?)</dd>", card, flags=re.S)
        assert re.findall(r"<[^>]*>", value) == ["<br>"]
    # The card's summary row, closed, is unchanged: no chip next to the title.
    summary = re.compile(r"<summary>.*?</summary>", flags=re.S)
    assert summary.findall(_html_cards(marked["html"], "Test Book")[0]) == summary.findall(
        _html_cards(plain["html"], "Test Book")[0]
    )


# --- The review cards ---------------------------------------------------------------------


def test_the_review_cards_carry_the_lines_and_a_card_stored_before_the_field_answers_none(tmp_path: Path) -> None:
    review = _review(tmp_path, stage=True, seed=_seeded_history())
    state_dir = review["state_dir"]

    result = read_cards(state_dir, CardQuery(search="Test Book"))
    (card,) = [card for card in result["cards"] if card["title"] == "Test Book"]
    assert card["amazon_lists"] == _card(review, "Test Book")["amazon_lists"] and len(card["amazon_lists"]) == 2
    assert result["field_labels"]["amazon_lists"] == DETAIL_LABEL

    path = snapshot_path(state_dir)
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    for stored in snapshot["cards"]:
        del stored["amazon_lists"]
    path.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

    old = read_cards(state_dir, CardQuery(page_size=50))
    assert old["status"] == "ok" and old["cards"]
    for stored in old["cards"]:
        assert stored["amazon_lists"] == []
        assert tuple(key for key in stored if key != "decision_sent_not_applied") == CARD_FIELDS

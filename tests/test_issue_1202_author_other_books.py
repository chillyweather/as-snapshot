"""A review card lists the author's other books already in Candidate History (#1202)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from state_store_support import seed_state

from autoscout.author_other_books import author_books_finder
from autoscout.candidate_identity import candidate_id_for
from autoscout.json_io import write_json
from autoscout.review_cards import CARD_FIELD_LABELS
from autoscout.review_cards import OK
from autoscout.review_cards import CardQuery
from autoscout.review_cards import read_cards
from autoscout.review_rendering import render_review
from tests.test_issue_916_duplicate_signals import _published

RUN_DATE = "2026-11-21"
LABEL = "Другие книги автора"
ALIASES: dict[str, Any] = {"version": 1, "aliases": {}, "candidates": {}}


def _book(title: str, authors: list[str], status: str = "", decided_on: str | None = None, **extra: Any) -> dict:
    key = f"{title.lower()}|{' & '.join(author.lower() for author in authors)}"
    record: dict[str, Any] = {
        "candidate_id": candidate_id_for(key),
        "identity_key": key,
        "title": title,
        "primary_authors": authors,
        "editor_status": status,
        "editor_note": "",
        "first_seen_date": "2026-10-10",
        "last_seen_date": "2026-10-10",
        **extra,
    }
    if status and decided_on:
        record["editor_decisions"] = [
            {"status": status, "note": "", "decision_date": decided_on, "description_digest": ""}
        ]
    return record


def _render(tmp_path: Path, current: list[dict], history: list[dict], **collections: Any) -> tuple[Path, Path]:
    state_dir, output_dir = tmp_path / "state", tmp_path / "run"
    state_dir.mkdir()
    output_dir.mkdir()
    write_json(
        output_dir / "scouting-candidates.json",
        [
            {
                "candidate_id": book["candidate_id"],
                "identity_key": book["identity_key"],
                "title": book["title"],
                "primary_authors": book["primary_authors"],
                "update_delta": "new",
                "priority_label": "A",
                "independent_signal_count": 2,
                "source_evidence": [{"source_name": "Source", "source_url": "https://example.test/book"}],
            }
            for book in current
        ],
    )
    seed_state(state_dir, candidate_history=history, **collections)
    write_json(
        output_dir / "run-summary.json", {"run_date": RUN_DATE, "operation_id": "op-1", "editor_facing_count": 1}
    )
    assert render_review(output_dir, state_dir) == 0
    return state_dir, output_dir


def _card_lines(output_dir: Path, book: dict) -> list[str] | None:
    """The lines of the book's «Другие книги автора» detail, or None when its card has none."""
    page = (output_dir / "weekly-review.html").read_text(encoding="utf-8")
    card = re.search(
        rf'<details class="cand[^"]*"[^>]*data-candidate-id="{book["candidate_id"]}">(.*?)</details>', page, re.S
    )
    assert card, book["title"]
    line = re.search(rf"<dt>{LABEL}</dt><dd>(.*?)</dd>", card.group(1), re.S)
    return line.group(1).split("<br>") if line else None


def test_a_card_shows_the_authors_earlier_decided_book_with_its_date(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer"])
    earlier = _book("Old Book", ["Ann Writer"], "interested", "2026-10-01")
    _state, output = _render(tmp_path, [current], [current, earlier])
    assert _card_lines(output, current) == ["«Old Book» — Интересно (2026-10-01)"]


def test_an_undated_or_outdated_decision_shows_no_date(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer"])
    undated = _book("Undated", ["Ann Writer"], "interested")
    # The log's latest entry is another decision than the record shows.
    changed = _book("Changed", ["Ann Writer"], "reject")
    changed["editor_decisions"] = [
        {"status": "interested", "note": "", "decision_date": "2026-10-01", "description_digest": ""}
    ]
    _state, output = _render(tmp_path, [current], [current, undated, changed])
    assert _card_lines(output, current) == ["«Changed» — Не подходит", "«Undated» — Интересно"]


def test_an_author_with_no_other_record_shows_no_line(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer"])
    other = _book("Other Book", ["Bob Other"], "interested", "2026-10-01")
    _state, output = _render(tmp_path, [current], [current, other])
    assert _card_lines(output, current) is None
    assert LABEL not in (output / "weekly-review.html").read_text(encoding="utf-8")


def test_an_edition_under_another_edition_line_is_not_listed_again(tmp_path: Path) -> None:
    current = _published("German title", "Original title", ["Ann Writer"])
    current["candidate_id"] = candidate_id_for(current["identity_key"])
    decided = _published("Spanish title", "Original title", ["Ann Writer"])
    decided.update(candidate_id=candidate_id_for(decided["identity_key"]), editor_status="interested")
    undecided = _published("French title", "Original title", ["Ann Writer"])
    undecided["candidate_id"] = candidate_id_for(undecided["identity_key"])
    different = _book("Another Work", ["Ann Writer"])
    _state, output = _render(tmp_path, [current], [current, decided, undecided, different])
    html = (output / "weekly-review.html").read_text(encoding="utf-8")
    assert "Уже рассматривали другое издание: «Spanish title»" in html
    assert _card_lines(output, current) == ["«Another Work» — без решения"]


def test_the_kimmerer_books_show_each_other(tmp_path: Path) -> None:
    author = ["Robin Wall Kimmerer"]
    braiding = _book("Braiding Sweetgrass", author, "reject", "2026-11-20")
    moss = _book("Gathering Moss: A Natural and Cultural History of Mosses", author, "interested", "2026-10-10")
    serviceberry = _book("The Serviceberry", author, "needs_deeper_analysis")
    books = [braiding, moss, serviceberry]
    _state, output = _render(tmp_path, books, books)
    braiding_line = "«Braiding Sweetgrass» — Не подходит (2026-11-20)"
    moss_line = "«Gathering Moss: A Natural and Cultural History of Mosses» — Интересно (2026-10-10)"
    serviceberry_line = "«The Serviceberry» — Нужен углублённый анализ"
    assert _card_lines(output, braiding) == [moss_line, serviceberry_line]
    assert _card_lines(output, moss) == [braiding_line, serviceberry_line]
    assert _card_lines(output, serviceberry) == [braiding_line, moss_line]


def test_one_shared_co_author_links_but_a_collective_or_placeholder_author_does_not(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer", "Varios autores", "Unknown author"])
    co_written = _book("Co-written", ["Bob Other", "Ann Writer"])
    collective = _book("Anthology", ["Varios autores"])
    collective_short = _book("Antología", ["VV. AA."])
    anonymous = _book("Lazarillo", ["Anónimo"])
    placeholder = _book("Mystery", ["Unknown author"])
    history = [current, co_written, collective, collective_short, anonymous, placeholder]
    _state, output = _render(tmp_path, [current], history)
    assert _card_lines(output, current) == ["«Co-written» — без решения"]


def test_a_hidden_book_is_listed_and_an_excluded_one_is_not(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer"])
    hidden = _book("Hidden Book", ["Ann Writer"], "reject", "2026-10-01")
    excluded = _book("Excluded Book", ["Ann Writer"])
    _state, output = _render(
        tmp_path,
        [current],
        [current, hidden],
        candidate_visibility=[{"identity_key": hidden["identity_key"], "visibility": "hidden"}],
        excluded_candidate_history=[excluded],
    )
    assert _card_lines(output, current) == ["«Hidden Book» — Не подходит (2026-10-01)"]


def test_a_record_merged_into_the_cards_book_does_not_list_itself() -> None:
    survivor = _book("Survivor", ["Ann Writer"])
    retired = _book("Retired Title", ["Ann Writer"])
    other = _book("Other", ["Ann Writer"])
    aliases = {
        **ALIASES,
        "redirects": {retired["candidate_id"]: survivor["candidate_id"]},
    }
    other_books = author_books_finder([survivor, retired, other], aliases, [])
    assert other_books(survivor) == ["«Other» — без решения"]
    assert other_books(other) == ["«Retired Title» — без решения", "«Survivor» — без решения"]


def test_decided_books_lead_then_undecided_each_by_title() -> None:
    author = ["Ann Writer"]
    books = [
        _book("Card", author),
        _book("A undecided", author),
        _book("B undated", author, "interested"),
        _book("D newer", author, "maybe_watch", "2026-11-01"),
        _book("C older", author, "reject", "2026-09-01"),
    ]
    assert author_books_finder(books, ALIASES, [])(books[0]) == [
        "«B undated» — Интересно",
        "«C older» — Не подходит (2026-09-01)",
        "«D newer» — Наблюдать (2026-11-01)",
        "«A undecided» — без решения",
    ]


def test_the_decision_log_changes_the_lines_only_by_their_dates(tmp_path: Path) -> None:
    """#1053 as narrowed by #1202: removing the log drops the dates and keeps the order."""
    current = _book("New Book", ["Ann Writer"])
    # Title order and date order disagree, so an order by date would move with the log.
    alpha = _book("Alpha", ["Ann Writer"], "interested")
    zulu = _book("Zulu", ["Ann Writer"], "reject", "2026-11-20")
    yankee = _book("Yankee", ["Ann Writer"], "maybe_watch", "2026-10-01")
    history = [current, alpha, zulu, yankee]
    (tmp_path / "with").mkdir()
    (tmp_path / "without").mkdir()
    _state, with_log = _render(tmp_path / "with", [current], history)
    undated = [{key: value for key, value in book.items() if key != "editor_decisions"} for book in history]
    _state, without_log = _render(tmp_path / "without", [current], undated)
    dated_lines = _card_lines(with_log, current)
    assert dated_lines == [
        "«Alpha» — Интересно",
        "«Yankee» — Наблюдать (2026-10-01)",
        "«Zulu» — Не подходит (2026-11-20)",
    ]
    assert [re.sub(r" \(\d{4}-\d{2}-\d{2}\)$", "", line) for line in dated_lines] == _card_lines(without_log, current)


def test_a_legacy_null_author_record_does_not_break_the_render(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer"])
    legacy = _book("Legacy", ["Ann Writer"])
    legacy["primary_authors"] = None
    _state, output = _render(tmp_path, [current], [current, legacy])
    assert _card_lines(output, current) is None


def test_a_legacy_string_author_links_like_the_same_author_in_a_list(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer"])
    legacy = _book("Legacy", ["Ann Writer"], "interested", "2026-10-01")
    legacy["primary_authors"] = "Ann Writer"
    _state, output = _render(tmp_path, [current], [current, legacy])
    assert _card_lines(output, current) == ["«Legacy» — Интересно (2026-10-01)"]


def test_a_record_the_review_never_shows_is_not_listed_but_a_hidden_one_is(tmp_path: Path) -> None:
    current = _book("New Book", ["Ron B. Davis"])
    # A legacy Audible course: source eligibility keeps it out of the review (non-book material).
    course = _book(
        "Chemistry and Our Universe",
        ["Ron B. Davis"],
        "reject",
        "2026-10-01",
        source_evidence=[{"source_name": "Audible Bestselling Science & Engineering Audiobooks"}],
    )
    hidden = _book("Hidden Book", ["Ron B. Davis"], "reject", "2026-10-02")
    _state, output = _render(
        tmp_path,
        [current],
        [current, course, hidden],
        candidate_visibility=[{"identity_key": hidden["identity_key"], "visibility": "hidden"}],
    )
    assert _card_lines(output, current) == ["«Hidden Book» — Не подходит (2026-10-02)"]


def test_a_generic_english_credit_links_nothing() -> None:
    for credit in ("Various Authors", "Anonymous", "Various", "Anon.", "AA. VV.", "Autores varios"):
        first = _book("First", [credit])
        second = _book("Second", [credit])
        assert author_books_finder([first, second], ALIASES, [])(first) == [], credit


def test_the_review_card_carries_the_line_and_its_label(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer"])
    earlier = _book("Old Book", ["Ann Writer"], "interested", "2026-10-01")
    state, _output = _render(tmp_path, [current], [current, earlier])
    result = read_cards(state, CardQuery(candidate_id=current["candidate_id"]))
    assert result["status"] == OK
    assert result["cards"][0]["author_other_books"] == ["«Old Book» — Интересно (2026-10-01)"]
    assert CARD_FIELD_LABELS["author_other_books"] == LABEL


def test_a_legacy_comma_list_with_a_tail_links_each_of_its_people() -> None:
    """#854 admission: a stored «…, and others» list names three people, not one."""
    card = _book("Crucial Conversations", ["Joseph Grenny"])
    legacy = _book("Crucial Accountability", ["Joseph Grenny"], "interested")
    legacy["primary_authors"] = ["Joseph Grenny, Kerry Patterson, Ron McMillan, and others"]
    assert author_books_finder([card, legacy], ALIASES, [])(card) == ["«Crucial Accountability» — Интересно"]


def test_a_bare_credential_links_nothing() -> None:
    first = _book("First", ["MD"])
    second = _book("Second", ["MD"])
    assert author_books_finder([first, second], ALIASES, [])(first) == []


def test_a_titleless_legacy_record_shows_the_title_its_card_shows(tmp_path: Path) -> None:
    current = _book("New Book", ["Ann Writer"])
    legacy = _book("old forgotten book", ["Ann Writer"], "interested")
    del legacy["title"]
    zulu = _book("Zulu", ["Ann Writer"], "reject")
    assert author_books_finder([current, legacy, zulu], ALIASES, [])(current) == [
        "«Old Forgotten Book» — Интересно",
        "«Zulu» — Не подходит",
    ]


def test_a_credential_joined_by_ampersand_links_nothing_but_the_named_author_still_links() -> None:
    """The stored value is split before admission, so «MD» never becomes an author."""
    first = _book("First", ["MD & Ann Writer"])
    second = _book("Second", ["MD & Bob Other"])
    assert author_books_finder([first, second], ALIASES, [])(first) == []
    co_written = _book("Co-written", ["Ann Writer & Bob Other"])
    ann = _book("Ann's Book", ["Ann Writer"])
    assert author_books_finder([co_written, ann], ALIASES, [])(ann) == ["«Co-written» — без решения"]


def test_the_date_is_the_one_of_the_decision_the_record_kept_after_a_merge() -> None:
    card = _book("Card", ["Ann Writer"])
    merged = _book("Merged", ["Ann Writer"], "maybe_watch")
    merged.update(editor_note="Kept note", editor_return_date="2027-03-01")
    merged["editor_decisions"] = [
        {
            "status": "maybe_watch",
            "note": "Kept note",
            "decision_date": "2026-09-01",
            "description_digest": "",
            "return_date": "2027-03-01",
        },
        {"status": "maybe_watch", "note": "Other note", "decision_date": "2026-11-01", "description_digest": ""},
    ]
    other_note = _book("Other note", ["Ann Writer"], "interested")
    other_note.update(editor_note="Now")
    other_note["editor_decisions"] = [
        {"status": "interested", "note": "Then", "decision_date": "2026-10-01", "description_digest": ""}
    ]
    assert author_books_finder([card, merged, other_note], ALIASES, [])(card) == [
        "«Merged» — Наблюдать (2026-09-01)",
        "«Other note» — Интересно",
    ]


def test_a_compact_generic_credit_links_nothing() -> None:
    for credit in ("VVAA", "AAVV"):
        first = _book("First", [credit])
        second = _book("Second", [credit])
        assert author_books_finder([first, second], ALIASES, [])(first) == [], credit


def test_titles_sort_ignoring_case() -> None:
    author = ["Simone Weil"]
    card = _book("Card", author)
    iliad = _book("La Ilíada o el poema de la fuerza", author)
    gravity = _book("La gravedad y la gracia", author)
    assert author_books_finder([card, iliad, gravity], ALIASES, [])(card) == [
        "«La gravedad y la gracia» — без решения",
        "«La Ilíada o el poema de la fuerza» — без решения",
    ]


def test_a_title_shows_cleaned_as_its_card_shows_it() -> None:
    card = _book("Card", ["Ann Writer"])
    escaped = _book("Wait for it&hellip;", ["Ann Writer"])
    assert author_books_finder([card, escaped], ALIASES, [])(card) == ["«Wait for it…» — без решения"]

"""What the Amazon list history knows about one book, one answer a marketplace (#1321).

Every history is built through the list pass with an injected date, capture
clock and page-fetch function, from the recorded pages of #1319 and pages made
from them; nothing is requested from Amazon. A second marketplace is written
through the history's own ``append_snapshot``, because the pass reads
amazon.com only. Each test asserts on the answers of ``AmazonListHistory.book``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import BookPosition
from autoscout.amazon_list_history import MarketplaceAnswer
from autoscout.amazon_list_history import Snapshot
from autoscout.amazon_list_history import StoredPosition
from autoscout.amazon_list_pass import PassSettings
from autoscout.amazon_list_pass import run_pass
from tests.test_issue_1319_amazon_list_pass import PAGE_1
from tests.test_issue_1319_amazon_list_pass import PAGE_2
from tests.test_issue_1319_amazon_list_pass import Site
from tests.test_issue_1319_amazon_list_pass import _card_markup
from tests.test_issue_1319_amazon_list_pass import _list
from tests.test_issue_1319_amazon_list_pass import _settings

# Rank 3 of the recorded page 1, with a card: 4.6 stars from 5,075 ratings.
SNOWBALL = "0553384619"
SNOWBALL_13 = "9780553384611"
# Rank 35 of the recorded page 1, a print position without a card.
CARDLESS = "0063480565"
# Rank 1 of the recorded page 1: a Kindle edition, with a card.
KINDLE = "B0H5L916Q4"

WEEK_1 = date(2026, 12, 2)
WEEK_2 = date(2026, 12, 9)
WEEK_3 = date(2026, 12, 16)
WEEK_4 = date(2026, 12, 23)
WEEK_5 = date(2026, 12, 30)


# --- Building pages and weeks --------------------------------------------------------------


def _swapped(body: str, one: str, other: str) -> str:
    """*body* with two identifiers trading places: ranks, cards and links."""
    return body.replace(one, "\0").replace(other, one).replace("\0", other)


def _without(body: str, identifier: str) -> str:
    """*body* with *identifier* replaced by a Kindle identifier on no other page."""
    assert identifier in body
    return body.replace(identifier, "B0NOTABOOK")


def _rated(body: str, rank: int, rating: str, count: str) -> str:
    """*body* with the card at *rank* (the recorded 4.6 stars from 5,075 ratings) showing another rating."""
    card = _card_markup(body, rank)
    assert "4.6 out of 5 stars" in card and "5,075" in card
    return body.replace(card, card.replace("4.6 out of 5 stars", f"{rating} out of 5 stars").replace("5,075", count))


def _week(settings: PassSettings, history: AmazonListHistory, day: date, pages: dict[str, tuple[str, str]]) -> None:
    site = Site(settings)
    for list_id, (first, second) in pages.items():
        site.serve(list_id, first, second)
    captured = datetime(day.year, day.month, day.day, 22, 40, 5, tzinfo=UTC)
    outcome = run_pass(settings, history, today=day, now=lambda: captured, fetch=site, pause=lambda _: None)
    assert list(outcome.stored) == list(pages)


def _german(day: date, *positions: StoredPosition, list_id: str = "biografien") -> Snapshot:
    return Snapshot("amazon.de", list_id, day, 187254, "Biografien", f"{day.isoformat()}T21:00:00Z", positions)


def _print(rank: int, identifier: str, rating: str | None = None, count: int | None = None) -> StoredPosition:
    card = rating is not None
    title = "The Snowball" if card else None
    return StoredPosition(rank, identifier, "print", SNOWBALL_13, card, title, None, rating, count)


def _weeks_with_a_skip(history: AmazonListHistory) -> None:
    """One list: rank 3 with a card, no snapshot in week 2, rank 35 without a card, off the list, back at rank 3."""
    settings = _settings(_list("a", 2))
    _week(settings, history, WEEK_1, {"a": (PAGE_1, PAGE_2)})
    _week(settings, history, WEEK_3, {"a": (_swapped(PAGE_1, SNOWBALL, CARDLESS), PAGE_2)})
    _week(settings, history, WEEK_4, {"a": (_without(PAGE_1, SNOWBALL), PAGE_2)})
    _week(settings, history, WEEK_5, {"a": (_rated(PAGE_1, 3, "4.5", "5,210"), PAGE_2)})


def _json(history: AmazonListHistory, isbn: str) -> str:
    return json.dumps([answer.as_dict() for answer in history.book(isbn)], sort_keys=True)


@pytest.fixture
def history(tmp_path: Path) -> AmazonListHistory:
    return AmazonListHistory(tmp_path / "history" / "history.sqlite3")


# --- Finding the book ----------------------------------------------------------------------


def test_an_isbn13_and_an_isbn10_find_the_same_print_entry_and_an_unknown_isbn_is_not_found(
    history: AmazonListHistory,
) -> None:
    _week(_settings(_list("a", 2)), history, WEEK_1, {"a": (PAGE_1, PAGE_2)})

    answers = history.book(SNOWBALL_13)

    assert answers == (
        MarketplaceAnswer(
            marketplace="amazon.com",
            positions=(
                BookPosition(
                    list_id="a",
                    category_number=2,
                    display_name="Biographies & Memoirs",
                    identifier=SNOWBALL,
                    snapshot_date=WEEK_1,
                    rank=3,
                    previous_snapshot_date=None,
                    previous_rank=None,
                    first_seen=WEEK_1,
                    weeks_on_list=1,
                ),
            ),
            rating="4.6",
            ratings_count=5075,
            rating_date=WEEK_1,
            last_seen=WEEK_1,
        ),
    )
    for spelling in (SNOWBALL, "0-553-38461-9", "978-0-553-38461-1", " 978 0553384611 "):
        assert history.book(spelling) == answers
    # An ISBN-10 whose check digit is X, written in lower case.
    assert [position.rank for position in history.book("164845089x")[0].positions] == [30]
    # A valid ISBN on no stored list, an invalid one and no ISBN at all.
    for unknown in ("9780306406157", "9780553384612", "12345", ""):
        assert history.book(unknown) == ()


def test_a_kindle_or_audio_identifier_is_never_returned(history: AmazonListHistory) -> None:
    # The Kindle edition at rank 1 carries the print book's title and a rating of its own.
    page = PAGE_1.replace(
        "In the Shadow of Eight: Surviving the Reality of My Childhood",
        "The Snowball: Warren Buffett and the Business of Life",
    )
    _week(_settings(_list("a", 2)), history, WEEK_1, {"a": (page, PAGE_2)})
    # An audio item stored with the book's ISBN-13 and a newer card of its own.
    audio = StoredPosition(1, "B0AUDIO001", "other", SNOWBALL_13, True, "The Snowball", None, "3.1", 12)
    history.append_snapshot(Snapshot("amazon.com", "audio", WEEK_2, 4, "Audible", "2026-12-09T21:00:00Z", (audio,)))

    (answer,) = history.book(SNOWBALL)

    assert [(position.list_id, position.identifier, position.rank) for position in answer.positions] == [
        ("a", SNOWBALL, 3)
    ]
    assert (answer.rating, answer.ratings_count, answer.rating_date, answer.last_seen) == ("4.6", 5075, WEEK_1, WEEK_1)
    assert KINDLE not in _json(history, SNOWBALL) and "B0AUDIO001" not in _json(history, SNOWBALL)
    assert history.book(KINDLE) == ()


def test_a_book_on_two_lists_of_one_marketplace_comes_back_once_with_a_position_on_each(
    history: AmazonListHistory,
) -> None:
    settings = _settings(_list("a", 2), {**_list("b", 77), "display_name": "Business Biographies"})
    _week(settings, history, WEEK_1, {"a": (PAGE_1, PAGE_2), "b": (_swapped(PAGE_1, SNOWBALL, CARDLESS), PAGE_2)})

    (answer,) = history.book(SNOWBALL)

    assert answer.marketplace == "amazon.com"
    assert [(position.list_id, position.display_name, position.rank) for position in answer.positions] == [
        ("a", "Biographies & Memoirs", 3),
        ("b", "Business Biographies", 35),
    ]
    assert (answer.rating, answer.ratings_count, answer.rating_date) == ("4.6", 5075, WEEK_1)


def test_a_book_under_two_print_identifiers_of_one_marketplace_is_one_book_at_its_better_rank(
    history: AmazonListHistory,
) -> None:
    _week(_settings(_list("a", 2)), history, WEEK_1, {"a": (PAGE_1, PAGE_2)})
    for day, ranks in ((WEEK_2, (2, 5)), (WEEK_3, (6, 4))):
        positions = (_print(ranks[0], SNOWBALL_13, "4.0", 10), _print(ranks[1], SNOWBALL, "4.6", 5080))
        history.append_snapshot(Snapshot("amazon.com", "x", day, 9, "Investing", f"{day}T21:00:00Z", positions))

    (answer,) = history.book(SNOWBALL)

    assert answer.positions[1] == BookPosition("x", 9, "Investing", SNOWBALL, WEEK_3, 4, WEEK_2, 2, WEEK_2, 2)
    # Of the newest date's cards, the one at the better rank gives the rating.
    assert (answer.rating, answer.ratings_count, answer.rating_date) == ("4.6", 5080, WEEK_3)

    # Another list of that date, captured later, gives it before any rank of list x.
    other = (_print(50, SNOWBALL, "3.9", 7),)
    history.append_snapshot(Snapshot("amazon.com", "w", WEEK_3, 8, "Business", "2026-12-16T21:05:00Z", other))
    (answer,) = history.book(SNOWBALL)
    assert [(position.list_id, position.rank) for position in answer.positions] == [("a", 3), ("w", 50), ("x", 4)]
    assert (answer.rating, answer.ratings_count, answer.rating_date) == ("3.9", 7, WEEK_3)


def test_of_two_lists_of_one_date_the_card_captured_later_gives_the_rating(history: AmazonListHistory) -> None:
    for list_id, captured, count in (("b", "08:03", 105), ("a", "08:00", 100)):
        positions = (_print(5, SNOWBALL, "4.6", count),)
        history.append_snapshot(
            Snapshot("amazon.com", list_id, WEEK_1, 9, "Investing", f"{WEEK_1}T{captured}:00Z", positions)
        )

    (answer,) = history.book(SNOWBALL)

    assert (answer.rating, answer.ratings_count, answer.rating_date) == ("4.6", 105, WEEK_1)


def test_of_two_lists_of_one_date_captured_at_once_the_first_by_list_id_then_rank_gives_the_rating(
    history: AmazonListHistory,
) -> None:
    captured = f"{WEEK_1}T08:00:00Z"
    lists = {
        "b": (_print(1, SNOWBALL, "4.6", 105),),
        "a": (_print(2, SNOWBALL_13, "4.6", 101), _print(7, SNOWBALL, "4.6", 100)),
    }
    for list_id, positions in lists.items():
        history.append_snapshot(Snapshot("amazon.com", list_id, WEEK_1, 9, "Investing", captured, positions))

    (answer,) = history.book(SNOWBALL)

    assert (answer.rating, answer.ratings_count) == ("4.6", 101)


# --- Several marketplaces ------------------------------------------------------------------


def test_two_marketplaces_give_two_answers_in_name_order_sharing_no_value(history: AmazonListHistory) -> None:
    history.append_snapshot(_german(WEEK_2, _print(7, SNOWBALL, "4.2", 310)))
    history.append_snapshot(_german(WEEK_3, _print(4, SNOWBALL)))
    _week(_settings(_list("a", 2)), history, WEEK_1, {"a": (PAGE_1, PAGE_2)})

    american, german = history.book(SNOWBALL_13)

    assert (american.marketplace, german.marketplace) == ("amazon.com", "amazon.de")
    assert german == MarketplaceAnswer(
        marketplace="amazon.de",
        positions=(BookPosition("biografien", 187254, "Biografien", SNOWBALL, WEEK_3, 4, WEEK_2, 7, WEEK_2, 2),),
        rating="4.2",
        ratings_count=310,
        rating_date=WEEK_2,
        last_seen=WEEK_3,
    )
    assert (american.rating, american.ratings_count, american.rating_date, american.last_seen) == (
        "4.6",
        5075,
        WEEK_1,
        WEEK_1,
    )
    assert [(position.list_id, position.rank, position.first_seen) for position in american.positions] == [
        ("a", 3, WEEK_1)
    ]
    assert not _values(american) & _values(german)


def _values(answer: MarketplaceAnswer) -> set[Any]:
    """Every value of *answer* that belongs to its marketplace: not the identifier, which is the book's."""
    values: set[Any] = {answer.rating, answer.ratings_count, answer.rating_date, answer.last_seen}
    for position in answer.positions:
        values |= {position.list_id, position.display_name, position.snapshot_date, position.rank}
        values |= {position.previous_snapshot_date, position.previous_rank, position.first_seen}
    return values - {None}


def test_a_card_less_position_keeps_the_earlier_card_of_its_own_marketplace_only(
    history: AmazonListHistory,
) -> None:
    settings = _settings(_list("a", 2))
    _week(settings, history, WEEK_1, {"a": (PAGE_1, PAGE_2)})
    _week(settings, history, WEEK_2, {"a": (_swapped(PAGE_1, SNOWBALL, CARDLESS), PAGE_2)})
    # A newer card on another marketplace rates the same book separately.
    history.append_snapshot(_german(WEEK_3, _print(9, SNOWBALL, "4.1", 88)))

    american, german = history.book(SNOWBALL)

    assert [(position.rank, position.previous_rank) for position in american.positions] == [(35, 3)]
    assert (american.rating, american.ratings_count, american.rating_date) == ("4.6", 5075, WEEK_1)
    assert (german.rating, german.ratings_count, german.rating_date) == ("4.1", 88, WEEK_3)
    assert not _values(american) & _values(german)


def test_each_marketplace_answer_carries_its_own_last_seen_date(history: AmazonListHistory) -> None:
    _weeks_with_a_skip(history)
    history.append_snapshot(_german(WEEK_2, _print(7, SNOWBALL)))
    history.append_snapshot(_german(WEEK_3, StoredPosition(1, KINDLE, "other", None, False, *(None,) * 4)))

    american, german = history.book(SNOWBALL)

    assert (american.last_seen, german.last_seen) == (WEEK_5, WEEK_2)
    # The book dropped off the German list: its answer stays, with no position.
    assert german.positions == ()
    assert (german.rating, german.ratings_count, german.rating_date) == (None, None, None)


# --- Over several weeks --------------------------------------------------------------------


def test_previous_rank_first_seen_and_weeks_on_list_never_fill_a_week_without_a_snapshot(
    tmp_path: Path,
) -> None:
    weeks = AmazonListHistory(tmp_path / "weeks" / "history.sqlite3")
    settings = _settings(_list("a", 2))
    _week(settings, weeks, WEEK_1, {"a": (PAGE_1, PAGE_2)})
    _week(settings, weeks, WEEK_3, {"a": (_swapped(PAGE_1, SNOWBALL, CARDLESS), PAGE_2)})

    # Week 2 has no snapshot: the snapshot before the newest is week 1's, and the book was on it twice, not three times.
    (position,) = weeks.book(SNOWBALL)[0].positions
    assert (position.snapshot_date, position.rank) == (WEEK_3, 35)
    assert (position.previous_snapshot_date, position.previous_rank) == (WEEK_1, 3)
    assert (position.first_seen, position.weeks_on_list) == (WEEK_1, 2)

    _week(settings, weeks, WEEK_4, {"a": (_without(PAGE_1, SNOWBALL), PAGE_2)})
    _week(settings, weeks, WEEK_5, {"a": (_rated(PAGE_1, 3, "4.5", "5,210"), PAGE_2)})

    # Not on the snapshot before the newest: no previous rank, though the list had that snapshot.
    (answer,) = weeks.book(SNOWBALL)
    assert answer.positions == (
        BookPosition("a", 2, "Biographies & Memoirs", SNOWBALL, WEEK_5, 3, WEEK_4, None, WEEK_1, 3),
    )
    assert (answer.rating, answer.ratings_count, answer.rating_date, answer.last_seen) == ("4.5", 5210, WEEK_5, WEEK_5)


def test_a_book_off_every_list_keeps_its_answer_with_its_last_seen_date_and_last_card(
    history: AmazonListHistory,
) -> None:
    settings = _settings(_list("a", 2))
    _week(settings, history, WEEK_1, {"a": (PAGE_1, PAGE_2)})
    _week(settings, history, WEEK_2, {"a": (_swapped(PAGE_1, SNOWBALL, CARDLESS), PAGE_2)})
    _week(settings, history, WEEK_3, {"a": (_without(PAGE_1, SNOWBALL), PAGE_2)})

    assert history.book(SNOWBALL) == (MarketplaceAnswer("amazon.com", (), "4.6", 5075, WEEK_1, WEEK_2),)


def test_the_same_pages_and_clock_give_byte_identical_answers(tmp_path: Path) -> None:
    answers = []
    for name in ("one", "two"):
        history = AmazonListHistory(tmp_path / name / "history.sqlite3")
        _weeks_with_a_skip(history)
        history.append_snapshot(_german(WEEK_2, _print(7, SNOWBALL, "4.2", 310)))
        answers.append(_json(history, SNOWBALL_13))

    assert answers[0] == answers[1]
    assert json.loads(answers[0])[1]["rating_date"] == "2026-12-09"


# --- The history keeps every snapshot ------------------------------------------------------


def test_a_two_year_old_snapshot_is_still_answered_and_no_snapshot_can_be_deleted(
    history: AmazonListHistory,
) -> None:
    two_years_ago = date(2024, 12, 4)
    settings = _settings(_list("a", 2))
    _week(settings, history, two_years_ago, {"a": (PAGE_1, PAGE_2)})
    _week(settings, history, WEEK_1, {"a": (_swapped(PAGE_1, SNOWBALL, CARDLESS), PAGE_2)})
    before = _json(history, SNOWBALL)

    (position,) = history.book(SNOWBALL)[0].positions
    assert (position.first_seen, position.weeks_on_list) == (two_years_ago, 2)
    assert (position.previous_snapshot_date, position.previous_rank) == (two_years_ago, 3)
    assert history.book(SNOWBALL)[0].rating_date == two_years_ago

    with closing(sqlite3.connect(history.path)) as connection:
        for statement in ("DELETE FROM positions", "DELETE FROM snapshots", "UPDATE positions SET rank = rank + 1"):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                connection.execute(statement)
    assert _json(history, SNOWBALL) == before


def test_a_lookup_answers_while_a_pass_holds_the_write_lock_and_sees_only_committed_snapshots(
    history: AmazonListHistory,
) -> None:
    _week(_settings(_list("a", 2)), history, WEEK_1, {"a": (PAGE_1, PAGE_2)})
    before = _json(history, SNOWBALL)

    writer = sqlite3.connect(history.path, isolation_level=None, timeout=0)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO snapshots VALUES ('amazon.com', 'a', ?, 2, 'B', 'T')", (WEEK_2.isoformat(),))
        writer.execute(
            "INSERT INTO positions VALUES ('amazon.com', 'a', ?, 1, ?, 'print', ?, 0, NULL, NULL, NULL, NULL)",
            (WEEK_2.isoformat(), SNOWBALL, SNOWBALL_13),
        )
        assert _json(history, SNOWBALL) == before
    finally:
        writer.execute("ROLLBACK")
        writer.close()

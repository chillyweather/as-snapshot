"""Editions of one work are linked by their shared catalogue work (#1353)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from autoscout.probable_duplicates import POSSIBLE_EDITIONS
from autoscout.probable_duplicates import PROBABLE_DUPLICATE
from autoscout.probable_duplicates import probable_duplicate_pairs
from autoscout.review_hiding import known_titles
from autoscout.review_hiding import link_names_the_same_book
from autoscout.work_age import BASIS_ISBN
from autoscout.work_age import BASIS_ORIGINAL_EDITION
from autoscout.work_age import BASIS_TITLE_AUTHOR
from autoscout.work_age import CATALOGUE_WORK_ONLY_SIGNAL
from autoscout.work_age import SAME_CATALOGUE_WORK_SIGNAL
from autoscout.work_age import STATUS_NOT_CHECKED
from autoscout.work_age import STATUS_NOT_FOUND
from autoscout.work_age import build_work_age
from autoscout.work_age import open_library_work_id
from tests.test_decided_edition_hidden import _render as render_hidden
from tests.test_issue_916_duplicate_signals import ALIASES
from tests.test_issue_916_duplicate_signals import _record
from tests.test_issue_1202_author_other_books import _book
from tests.test_issue_1202_author_other_books import _card_lines
from tests.test_issue_1202_author_other_books import _render as render_other_books

WORK = "https://openlibrary.org/works/OL1968368W"
OTHER_WORK = "https://openlibrary.org/works/OL1W"
ENGLISH = "The 48 Laws of Power"
GERMAN = "Power: Die 48 Gesetze der Macht"
# A valid, different ISBN each source gave: two editions of one work.
ENGLISH_ISBN = "9780140280197"
GERMAN_ISBN = "9783423345491"


def _found(basis: str = BASIS_ISBN, source_url: str = WORK) -> dict[str, Any]:
    return build_work_age(
        status="found",
        lookup_date="2026-12-01",
        first_publish_year=1998,
        edition_count=40,
        basis=basis,
        source_url=source_url,
    )


def _editions(
    english_basis: str = BASIS_ISBN, german_basis: str = BASIS_ISBN, german_author: str = "Robert Greene"
) -> tuple[dict[str, Any], dict[str, Any]]:
    english = _record(ENGLISH, ["Robert Greene"], isbn=ENGLISH_ISBN, work_age=_found(english_basis))
    german = _record(GERMAN, [german_author], isbn=GERMAN_ISBN, work_age=_found(german_basis))
    return english, german


def _keys(pair: dict[str, Any]) -> set[str]:
    return {record["identity_key"] for record in pair["records"]}


def test_two_titles_of_one_catalogue_work_are_possible_editions() -> None:
    english, german = _editions()

    report = probable_duplicate_pairs([english, german], ALIASES)

    (pair,) = report["pairs"]
    assert pair["kind"] == POSSIBLE_EDITIONS
    assert SAME_CATALOGUE_WORK_SIGNAL in pair["signals"]
    assert {"shared_surname", "same_given_name"} <= set(pair["signals"])
    assert _keys(pair) == {english["identity_key"], german["identity_key"]}
    assert report["counts"][POSSIBLE_EDITIONS] == 1


def test_the_work_address_is_compared_without_surrounding_space_or_a_trailing_slash() -> None:
    english, german = _editions()
    german["work_age"] = _found(source_url=f"{WORK}/")

    (pair,) = probable_duplicate_pairs([english, german], ALIASES)["pairs"]

    assert SAME_CATALOGUE_WORK_SIGNAL in pair["signals"]


def test_authors_that_share_no_surname_token_still_pair_on_the_work() -> None:
    english = _record(ENGLISH, ["Robert Greene"], isbn=ENGLISH_ISBN, work_age=_found())
    transliterated = _record("48 законов власти", ["Роберт Грин"], isbn="9785961424969", work_age=_found())

    (pair,) = probable_duplicate_pairs([english, transliterated], ALIASES)["pairs"]

    assert pair["kind"] == POSSIBLE_EDITIONS
    assert set(pair["signals"]) == {CATALOGUE_WORK_ONLY_SIGNAL, "different_isbns", SAME_CATALOGUE_WORK_SIGNAL}


@pytest.mark.parametrize(
    ("english_basis", "german_basis"),
    [
        (BASIS_ISBN, BASIS_ISBN),
        (BASIS_TITLE_AUTHOR, BASIS_ISBN),
        (BASIS_ISBN, BASIS_ORIGINAL_EDITION),
        (BASIS_ORIGINAL_EDITION, BASIS_TITLE_AUTHOR),
    ],
)
def test_a_pair_only_the_work_reports_stays_a_hint_whatever_the_lookup(english_basis: str, german_basis: str) -> None:
    (pair,) = probable_duplicate_pairs(list(_editions(english_basis, german_basis)), ALIASES)["pairs"]

    assert {SAME_CATALOGUE_WORK_SIGNAL, CATALOGUE_WORK_ONLY_SIGNAL} <= set(pair["signals"])
    assert not link_names_the_same_book(pair["signals"], ([ENGLISH], [GERMAN]))


def test_different_titles_on_one_work_with_a_missing_author_are_only_editions() -> None:
    first = _record("The Long Way Home", ["Ann Writer"], work_age=_found())
    second = _record("The Long Way Home Again", [], work_age=_found())

    (pair,) = probable_duplicate_pairs([first, second], ALIASES)["pairs"]

    assert pair["kind"] == POSSIBLE_EDITIONS
    assert set(pair["signals"]) == {CATALOGUE_WORK_ONLY_SIGNAL, SAME_CATALOGUE_WORK_SIGNAL}


def test_a_pair_another_rule_reports_gains_the_signal_once() -> None:
    from tests.test_issue_969_original_edition_review import edition

    first = _record("Ahora", ["Ann Writer"], original_edition=edition(), work_age=_found(source_url=OTHER_WORK))
    second = _record("Somewhere Towards the End", ["Ann Writer"], work_age=_found(source_url=OTHER_WORK))

    (pair,) = probable_duplicate_pairs([first, second], ALIASES)["pairs"]

    assert pair["kind"] == POSSIBLE_EDITIONS
    assert {"original_title", SAME_CATALOGUE_WORK_SIGNAL} <= set(pair["signals"])
    assert CATALOGUE_WORK_ONLY_SIGNAL not in pair["signals"]


def test_a_same_title_pair_keeps_its_kind_and_gains_the_signal() -> None:
    first = _record(ENGLISH, ["Robert Greene"], work_age=_found())
    second = _record(ENGLISH, ["Robert Greene"], identity_key="other-key", work_age=_found())

    (pair,) = probable_duplicate_pairs([first, second], ALIASES)["pairs"]

    assert pair["kind"] == PROBABLE_DUPLICATE
    assert SAME_CATALOGUE_WORK_SIGNAL in pair["signals"]
    assert CATALOGUE_WORK_ONLY_SIGNAL not in pair["signals"]


def test_a_same_title_pair_only_the_work_reports_is_possible_editions() -> None:
    first = _record(ENGLISH, ["Robert Greene"], work_age=_found())
    second = _record(ENGLISH, ["Joost Elffers"], work_age=_found())

    report = probable_duplicate_pairs([first, second], ALIASES)

    (pair,) = report["pairs"]
    assert pair["kind"] == POSSIBLE_EDITIONS
    assert set(pair["signals"]) == {CATALOGUE_WORK_ONLY_SIGNAL, SAME_CATALOGUE_WORK_SIGNAL}
    assert report["author_disagreements"] == []


def test_a_contained_title_keeps_its_kind_and_gains_the_signal() -> None:
    short = _record("Glad I'm Still Alive", ["Christopher Lloyd"], work_age=_found(source_url=OTHER_WORK))
    full = _record("I’m Glad I’m Still Alive", ["Christopher Lloyd"], work_age=_found(source_url=OTHER_WORK))

    (pair,) = probable_duplicate_pairs([short, full], ALIASES)["pairs"]

    assert pair["kind"] == PROBABLE_DUPLICATE
    assert {"title_containment", SAME_CATALOGUE_WORK_SIGNAL} <= set(pair["signals"])
    assert CATALOGUE_WORK_ONLY_SIGNAL not in pair["signals"]


@pytest.mark.parametrize(
    "german_work_age",
    [
        build_work_age(status=STATUS_NOT_FOUND, lookup_date="2026-12-01", basis=BASIS_ISBN),
        build_work_age(status=STATUS_NOT_CHECKED, lookup_date="2026-12-01"),
        {**_found(), "source_url": ""},
        {**_found(), "status": "unknown"},
        _found(source_url=OTHER_WORK),
        None,
    ],
)
def test_a_work_age_that_names_no_shared_found_work_links_nothing(german_work_age: Any) -> None:
    english = _record(ENGLISH, ["Robert Greene"], work_age=_found())
    german = _record(GERMAN, ["Robert Greene"], work_age=german_work_age)

    assert probable_duplicate_pairs([english, german], ALIASES)["pairs"] == []


@pytest.mark.parametrize(
    "address",
    [
        "https://openlibrary.org/works/",
        "https://openlibrary.org/works",
        "https://openlibrary.org/",
        "https://openlibrary.org/books/OL1M",
        "https://openlibrary.org/works/OL1W/editions",
        "https://openlibrary.org/works/search",
        "https://openlibrary.org/works/OL9036414M",
    ],
)
def test_an_address_that_names_no_work_links_nothing(address: str) -> None:
    english = _record(ENGLISH, ["Robert Greene"], work_age=_found(source_url=address))
    german = _record(GERMAN, ["Robert Greene"], work_age=_found(source_url=address))

    assert probable_duplicate_pairs([english, german], ALIASES)["pairs"] == []


def test_already_merged_and_dismissed_pairs_are_skipped_and_counted_once() -> None:
    english, german = _editions()
    english["candidate_id"], german["candidate_id"] = "candidate-a", "candidate-b"

    dismissed = probable_duplicate_pairs(
        [english, german], ALIASES, [{"candidate_ids": ["candidate-b", "candidate-a"]}]
    )
    assert dismissed["pairs"] == []
    assert dismissed["counts"]["skipped_dismissed"] == 1

    table = {
        "version": 2,
        "aliases": {},
        "candidates": {"candidate-b": {"candidate_id": "candidate-b", "redirect_to": "candidate-a"}},
        "redirects": {"candidate-b": "candidate-a"},
        "durable_merges": [],
    }
    merged = probable_duplicate_pairs([english, german], table)
    assert merged["pairs"] == []
    assert merged["counts"]["skipped_already_merged"] == 1


def test_a_pair_both_rules_find_is_skipped_once() -> None:
    from tests.test_issue_969_original_edition_review import edition

    first = _record("Ahora", ["Ann Writer"], original_edition=edition(), work_age=_found(source_url=OTHER_WORK))
    second = _record("Somewhere Towards the End", ["Ann Writer"], work_age=_found(source_url=OTHER_WORK))
    first["candidate_id"], second["candidate_id"] = "candidate-a", "candidate-b"

    report = probable_duplicate_pairs([first, second], ALIASES, [{"candidate_ids": ["candidate-a", "candidate-b"]}])

    assert report["counts"]["skipped_dismissed"] == 1


DIFFERENT_SUBTITLES = (["Power: Die 48 Gesetze der Macht"], ["Power: The 48 Laws"])


@pytest.mark.parametrize("given", ["same_given_name", "nickname"])
@pytest.mark.parametrize("tie", [[], ["translated_title"], ["isbn_match"]])
def test_a_shared_work_changes_nothing_for_a_pair_another_rule_reports(given: str, tie: list[str]) -> None:
    signals = ["shared_surname", given, *tie]
    for titles in (DIFFERENT_SUBTITLES, ([ENGLISH], [ENGLISH]), ([GERMAN], [ENGLISH])):
        assert link_names_the_same_book([*signals, SAME_CATALOGUE_WORK_SIGNAL], titles) == link_names_the_same_book(
            signals, titles
        )
    if "isbn_match" not in tie:
        assert not link_names_the_same_book([*signals, SAME_CATALOGUE_WORK_SIGNAL], DIFFERENT_SUBTITLES)


def test_a_shared_work_alone_stays_a_hint() -> None:
    signals = [CATALOGUE_WORK_ONLY_SIGNAL, SAME_CATALOGUE_WORK_SIGNAL, "same_given_name", "shared_surname"]
    assert not link_names_the_same_book(signals, ([ENGLISH], [GERMAN]))
    assert not link_names_the_same_book(signals, ([ENGLISH], [ENGLISH]))


@pytest.mark.parametrize(
    "signals",
    [
        ["different_given_name", "shared_surname", SAME_CATALOGUE_WORK_SIGNAL],
        ["initial", "shared_surname", SAME_CATALOGUE_WORK_SIGNAL],
        ["author_missing", SAME_CATALOGUE_WORK_SIGNAL],
        [SAME_CATALOGUE_WORK_SIGNAL],
        ["same_given_name", "shared_surname", SAME_CATALOGUE_WORK_SIGNAL, "title_containment"],
    ],
)
def test_a_shared_work_without_the_same_person_or_with_a_contained_title_stays_a_hint(signals: list[str]) -> None:
    assert not link_names_the_same_book(signals, DIFFERENT_SUBTITLES)


def test_the_german_edition_of_a_rejected_book_stays_as_another_edition(tmp_path: Path) -> None:
    english, german = _editions()
    (pair,) = probable_duplicate_pairs([english, german], ALIASES)["pairs"]
    assert pair["kind"] == POSSIBLE_EDITIONS
    english.update(editor_status="reject")

    html, _, hidden = render_hidden(tmp_path, german, [english])

    assert hidden == []
    assert f"Уже рассматривали другое издание: «{ENGLISH}»" in html


def test_a_german_work_age_by_title_and_author_keeps_the_card_as_another_edition(tmp_path: Path) -> None:
    english, german = _editions(german_basis=BASIS_TITLE_AUTHOR)
    english.update(editor_status="reject")

    html, _, hidden = render_hidden(tmp_path, german, [english])

    assert hidden == []
    assert f"Уже рассматривали другое издание: «{ENGLISH}»" in html


def test_neither_edition_lists_the_other_among_the_authors_other_books(tmp_path: Path) -> None:
    english = _book(ENGLISH, ["Robert Greene"], "reject", "2026-10-01", work_age=_found())
    german = _book(GERMAN, ["Robert Greene"], "reject", "2026-10-02", work_age=_found())
    other = _book("Mastery", ["Robert Greene"])

    _state, output = render_other_books(tmp_path, [english, german], [english, german, other])

    assert _card_lines(output, english) == ["«Mastery» — без решения"]
    assert _card_lines(output, german) == ["«Mastery» — без решения"]


def test_a_german_work_age_by_original_edition_keeps_the_card_as_another_edition(tmp_path: Path) -> None:
    english, german = _editions(german_basis=BASIS_ORIGINAL_EDITION)
    english.update(editor_status="reject")

    html, _, hidden = render_hidden(tmp_path, german, [english])

    assert hidden == []
    assert f"Уже рассматривали другое издание: «{ENGLISH}»" in html


def test_two_volumes_of_one_main_title_found_through_the_original_are_not_withheld(tmp_path: Path) -> None:
    rejected = _record("Power: The Rise", ["Robert Greene"], work_age=_found(BASIS_ORIGINAL_EDITION))
    volume = _record("Power: The Fall", ["Robert Greene"], work_age=_found(BASIS_ORIGINAL_EDITION))
    rejected.update(editor_status="reject")

    _html, _, hidden = render_hidden(tmp_path, volume, [rejected])

    assert hidden == []


def test_an_unverified_english_title_never_ties_a_weak_catalogue_link(tmp_path: Path) -> None:
    english = _record(ENGLISH, ["Robert Greene"], work_age=_found())
    untitled = {
        "identity_key": "die 48 gesetze der macht|robert greene",
        "primary_authors": ["Robert Greene"],
        "english_title": ENGLISH,
        "work_age": _found(BASIS_TITLE_AUTHOR),
    }

    (pair,) = probable_duplicate_pairs([english, untitled], ALIASES)["pairs"]

    assert CATALOGUE_WORK_ONLY_SIGNAL in pair["signals"]
    assert not link_names_the_same_book(pair["signals"], (known_titles(english), known_titles(untitled)))

    english.update(editor_status="reject")
    _html, _, hidden = render_hidden(tmp_path, untitled, [english])
    assert hidden == []


@pytest.mark.parametrize("address", [WORK, f"{WORK}/", f"  {WORK}/ "])
def test_an_open_library_work_identifier_is_read_from_its_address(address: str) -> None:
    assert open_library_work_id(address) == "OL1968368W"


@pytest.mark.parametrize(
    "address",
    [
        "https://openlibrary.org/works/search",
        "https://openlibrary.org/works/OL9036414M",
        "https://openlibrary.org/works/OL1W/editions",
        "https://openlibrary.org/works/ol1w",
        "https://openlibrary.org/works/OLW",
        "",
        "https://example.org/works/OL1968368W",
    ],
)
def test_anything_but_an_open_library_work_identifier_names_no_work(address: str) -> None:
    assert open_library_work_id(address) == ""


def test_a_record_whose_title_normalizes_to_nothing_links_nothing() -> None:
    untitled = _record("∞", ["Robert Greene"], work_age=_found())
    english = _record(ENGLISH, ["Robert Greene"], work_age=_found())

    report = probable_duplicate_pairs([untitled, english], ALIASES)

    assert report["pairs"] == []
    assert report["counts"][POSSIBLE_EDITIONS] == 0


def test_two_titles_without_a_confirmed_original_get_no_original_title_signal() -> None:
    english, german = _editions(BASIS_TITLE_AUTHOR, BASIS_TITLE_AUTHOR)

    (pair,) = probable_duplicate_pairs([english, german], ALIASES)["pairs"]

    assert "original_title" not in pair["signals"]
    assert CATALOGUE_WORK_ONLY_SIGNAL in pair["signals"]


def test_an_empty_title_never_matches_a_missing_original_title() -> None:
    from autoscout.probable_duplicates import _edition_signals

    untitled = _record("∞", ["Robert Greene"])
    english = _record(ENGLISH, ["Robert Greene"])

    assert _edition_signals(untitled, english) == []
    assert _edition_signals(english, untitled) == []

"""The same-work matcher is told whether the title is the confirmed original, its language and the listing's (#1301)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from russian_edition_support import EMPTY_ANSWERS
from russian_edition_support import FakeFetcher
from russian_edition_support import FakeMatcher
from russian_edition_support import book
from russian_edition_support import history
from russian_edition_support import recorded
from russian_edition_support import run
from russian_edition_support import workspace

from autoscout.russian_edition import TitleGroup
from autoscout.russian_edition_completion import MATCH_ITEM_FIELDS
from autoscout.russian_edition_completion import MATCH_PROMPT
from autoscout.russian_edition_completion import CodexSameWorkMatcher
from autoscout.russian_edition_completion import first_published_year
from autoscout.russian_edition_completion import match_item
from autoscout.russian_edition_sources import SOURCE_RSL
from autoscout.russian_edition_sources import EditionEntry

PERRY = "c-perry"
GERMAN_TITLE = "Das Buch, von dem du dir wünschst, deine Eltern hätten es gelesen"
GERMAN_SIGNAL = {"source_name": "Amazon.de Charts Meistgelesene Sachbücher", "language": "de"}


def _groups() -> list[TitleGroup]:
    title = "[editor note withheld]"
    entry = EditionEntry(source="rsl", title=title, authors=("Перри, Филиппа",), language="rus", url="", year=2020)
    return [TitleGroup(key=title.casefold(), entries=[entry])]


def _perry(**extra: Any) -> dict[str, Any]:
    return book(PERRY, GERMAN_TITLE, "Philippa Perry", primary_signal=GERMAN_SIGNAL, **extra)


def _title_fields(item: dict[str, Any]) -> tuple[Any, ...]:
    return item["title"], item["title_language"], item["title_is_confirmed_original"], item["listing_language"]


def test_a_confirmed_original_title_is_sent_as_the_confirmed_original_in_its_language():
    edition = {
        "status": "confirmed",
        "original_title": "The Book You Wish Your Parents Had Read",
        "original_language": "en",
        "language_confirmed": True,
    }

    item = match_item(_perry(english_title="The Book Your Parents Should Have Read", original_edition=edition), [])

    assert tuple(item) == MATCH_ITEM_FIELDS
    assert _title_fields(item) == ("The Book You Wish Your Parents Had Read", "en", True, "de")


def test_a_book_without_a_confirmed_original_is_sent_as_not_the_original():
    item = match_item(_perry(original_edition={"status": "not_found", "original_title": ""}), _groups())

    assert tuple(item) == MATCH_ITEM_FIELDS
    assert _title_fields(item) == (GERMAN_TITLE, None, False, "de")
    assert [entry["number"] for entry in item["russian_titles"]] == [1]


def test_an_unconfirmed_original_language_is_not_sent_as_the_title_language():
    edition = {
        "status": "confirmed",
        "original_title": "The Book You Wish Your Parents Had Read",
        "original_language": "en",
        "language_confirmed": False,
    }

    item = match_item(_perry(original_edition=edition), [])

    assert _title_fields(item) == ("The Book You Wish Your Parents Had Read", None, True, "de")


def test_an_english_title_helper_is_sent_as_english_and_not_the_original():
    item = match_item(_perry(english_title="The Book You Wish Your Parents Had Read"), [])

    assert _title_fields(item) == ("The Book You Wish Your Parents Had Read", "en", False, "de")


def test_the_listing_language_is_not_sent_as_the_language_of_the_books_own_title():
    # An English memoir found on Nonfiction.fr, with no English title helper.
    memoir = book("c-memoir", "Music Sets You Free. A Memoir", "Iggy Pop", primary_signal={"language": "fr"})

    item = match_item(memoir, [])

    assert _title_fields(item) == ("Music Sets You Free. A Memoir", None, False, "fr")


def test_the_listing_language_falls_back_to_the_one_language_all_sources_share():
    shared = book(PERRY, GERMAN_TITLE, "Philippa Perry", source_evidence=[{"language": "de"}, {"language": "DE"}])
    mixed = book(PERRY, GERMAN_TITLE, "Philippa Perry", source_evidence=[{"language": "de"}, {"language": "en"}])
    unknown = book(PERRY, GERMAN_TITLE, "Philippa Perry")

    assert match_item(shared, [])["listing_language"] == "de"
    assert match_item(mixed, [])["listing_language"] is None
    assert match_item(unknown, [])["listing_language"] is None


class _Runner:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def __call__(self, command: list[str], **kwargs: Any) -> Any:
        isolated = Path(command[command.index("-C") + 1])
        self.items = json.loads((isolated / "items.json").read_text(encoding="utf-8"))
        response_path = Path(command[command.index("--output-last-message") + 1])
        response_path.write_text(json.dumps({"matches": [{"candidate_id": PERRY, "number": 1}]}), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


@pytest.mark.usefixtures("pin_on_codex_cli")
def test_the_codex_matcher_sends_exactly_the_match_item_fields():
    item = {**match_item(_perry(), _groups()), "editor_note": "EDITOR-NOTE-SECRET"}
    runner = _Runner()

    answer = CodexSameWorkMatcher(runner=runner, model="", reasoning_effort="").match([item], timeout=60.0)

    assert answer == {PERRY: 1}
    assert [tuple(sent) for sent in runner.items] == [MATCH_ITEM_FIELDS]
    assert runner.items[0]["title_is_confirmed_original"] is False
    assert (runner.items[0]["title_language"], runner.items[0]["listing_language"]) == (None, "de")


def test_the_prompt_names_every_book_field_and_allows_a_translated_title():
    described = [name for name in MATCH_ITEM_FIELDS if name not in {"candidate_id", "russian_titles"}]

    assert [name for name in described if name not in MATCH_PROMPT] == []
    assert "title_is_confirmed_original is false" in MATCH_PROMPT
    assert "not literal translations" in MATCH_PROMPT
    assert "null when unsure" in MATCH_PROMPT


# ── The work's first year: a translation's age is not the work's ──────────

PITY = "[editor note withheld] (и как повезло моим детям, что теперь об этом знаю я)"


def _work_age(year: int, basis: str = "title_author") -> dict[str, Any]:
    return {
        "status": "found",
        "first_publish_year": year,
        "edition_count": 1,
        "basis": basis,
        "source": "open_library",
        "source_url": "https://openlibrary.org/works/OL1W",
        "lookup_date": "2026-11-19",
    }


def _rsl_answer(record_id: str, title: str, year: int) -> str:
    """A State Library author answer in the recorded markup, one record credited to «Перри, Филиппа»."""
    head = title.split(" (")[0]
    content = (
        '<div class="row rsl-search-results">\n'
        f'<div class="row search-container pt10" data-id="{record_id}">\n'
        f'<div class="rsl-item-nocover rsl-item-nocover-descr">{head}</div>\n'
        f'<b class="js-item-authorinfo" data-id="{record_id}"><b>Перри</b>, <b>Филиппа</b>.</b>\n'
        f'<span class="js-item-maininfo" data-id="{record_id}">{title} / <b>Филиппа</b> <b>Перри</b> ; '
        f"перевод с английского. - Москва : Бомбора, {year}. - 300 с.; 21 см.</span>\n"
        f'<a class="rsl-modal" href="/ru/record/{record_id}" target="_blank" data-rid="{record_id}">Описание</a>\n'
        "</div>\n</div>"
    )
    return json.dumps({"TotalHits": 1, "content": content}, ensure_ascii=False)


def test_a_known_non_english_title_looked_up_by_its_own_title_carries_no_first_year():
    perry = _perry(work_age=_work_age(2021), original_edition={"status": "not_found", "original_title": ""})

    assert first_published_year(perry) is None
    assert match_item(perry, [])["first_published_year"] is None


def test_perrys_russian_edition_dated_before_her_german_edition_is_confirmed(tmp_path):
    # Her record carries the English title as a rendering; her own title is the German one.
    perry = _perry(
        work_age=_work_age(2021),
        original_edition={"status": "not_found", "original_title": ""},
        english_title="The Book You Wish Your Parents Had Read",
        russian_author_name="Филиппа Перри",
    )
    state_dir, output_dir = workspace(tmp_path, [perry])
    answers = {**EMPTY_ANSWERS, SOURCE_RSL: _rsl_answer("01010000001", PITY, 2020)}
    matcher = FakeMatcher({PERRY: "Как жаль"})

    run(state_dir, output_dir, fetcher=FakeFetcher(answers), matcher=matcher)

    assert [entry["title"] for entry in matcher.calls[0][0]["russian_titles"]] == [PITY]
    edition = history(state_dir)[0]["russian_edition"]
    assert edition["status"] == "confirmed"
    assert (edition["russian_title"].startswith("Как жаль"), edition["year"]) == (True, 2020)


def test_an_english_title_keeps_its_work_age_year_and_the_guard_still_applies(tmp_path):
    # «Стакан всегда наполовину полон» is in the State Library from 2020; The Anxious Generation is from 2024.
    haidt = book("c-haidt", "The Anxious Generation", "Jonathan Haidt", first_year=2024)
    haidt["primary_signal"] = {"language": "en"}
    state_dir, output_dir = workspace(tmp_path, [haidt])

    run(
        state_dir,
        output_dir,
        fetcher=FakeFetcher(recorded("anxious-generation")),
        matcher=FakeMatcher({"c-haidt": "Стакан всегда наполовину полон"}),
    )

    assert first_published_year(haidt) == 2024
    assert history(state_dir)[0]["russian_edition"]["status"] == "no_find"


def test_a_book_an_english_source_listed_too_keeps_its_work_age_year_on_a_non_english_list(tmp_path):
    # Listed under its English title by an English source, so a French primary list does not make it a translation.
    haidt = book("c-haidt", "The Anxious Generation", "Jonathan Haidt", first_year=2024)
    haidt.update(primary_signal={"language": "fr"}, source_evidence=[{"language": "fr"}, {"language": "en"}])
    state_dir, output_dir = workspace(tmp_path, [haidt])

    run(
        state_dir,
        output_dir,
        fetcher=FakeFetcher(recorded("anxious-generation")),
        matcher=FakeMatcher({"c-haidt": "Стакан всегда наполовину полон"}),
    )

    assert first_published_year(haidt) == 2024
    assert history(state_dir)[0]["russian_edition"]["status"] == "no_find"


def test_a_title_copied_into_the_english_title_is_no_evidence_of_an_english_work():
    copied = book(
        "c-corona",
        "Corona Nostra",
        "Author",
        work_age=_work_age(2021),
        primary_signal={"language": "es"},
        source_evidence=[{"language": "es"}],
        english_title="Corona Nostra",
        english_title_type="original",
    )

    assert first_published_year(copied) is None
    assert _title_fields(match_item(copied, [])) == ("Corona Nostra", None, False, "es")


def test_an_english_rendering_is_sent_as_english_on_a_non_english_list():
    for title_type in ("generated_rendering", "sourced_published"):
        item = match_item(
            _perry(english_title="The Book You Wish Your Parents Had Read", english_title_type=title_type), []
        )

        assert _title_fields(item) == ("The Book You Wish Your Parents Had Read", "en", False, "de")


def test_a_work_age_looked_up_by_the_confirmed_original_counts_for_a_translated_title():
    edition = {
        "status": "confirmed",
        "original_title": "The Book You Wish Your Parents Had Read",
        "original_language": "en",
        "original_first_published_year": 2018,
    }
    perry = _perry(work_age=_work_age(2019, basis="original_edition"), original_edition=edition)

    assert first_published_year(perry) == 2019


def test_a_title_of_unknown_language_keeps_its_work_age_year():
    unknown = book(PERRY, GERMAN_TITLE, "Philippa Perry", work_age=_work_age(2021))

    assert first_published_year(unknown) == 2021

"""Model-proposed Cyrillic spellings of the author's name in the Russian-edition pass (#1300)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import pytest
from russian_edition_support import EMPTY_ANSWERS
from russian_edition_support import LITRES_EMPTY
from russian_edition_support import LIVELIB_EMPTY
from russian_edition_support import RSL_EMPTY
from russian_edition_support import TODAY
from russian_edition_support import FakeClock
from russian_edition_support import FakeFetcher
from russian_edition_support import FakeMatcher
from russian_edition_support import FakeProposer
from russian_edition_support import book
from russian_edition_support import by_id
from russian_edition_support import history
from russian_edition_support import litres_answer
from russian_edition_support import livelib_page
from russian_edition_support import recorded
from russian_edition_support import run
from russian_edition_support import workspace
from state_store_support import state_snapshot

from autoscout.__main__ import main
from autoscout.russian_edition import SPELLING_RESPONSE_SCHEMA
from autoscout.russian_edition import accepted_spellings
from autoscout.russian_edition_completion import MIN_SPELLING_SECONDS
from autoscout.russian_edition_completion import SPELLING_CALL_TIMEOUT_SECONDS
from autoscout.russian_edition_completion import SPELLING_RESERVE_SECONDS
from autoscout.russian_edition_completion import CodexAuthorSpellingProposer
from autoscout.russian_edition_completion import ProductionRussianEditionCompletionStage
from autoscout.russian_edition_sources import SOURCE_LITRES
from autoscout.russian_edition_sources import SOURCE_RSL
from autoscout.russian_edition_sources import SOURCE_WIKIDATA

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "issue-1300-author-spellings"
# The pilot config: LiveLib off since 2026-11-22.
PILOT_SOURCES = (SOURCE_WIKIDATA, SOURCE_RSL, SOURCE_LITRES)

MACAULAY = "David Macaulay"
MACAULAY_ID = "c-macaulay"
NEUS = "Nora Neus"
NEUS_ID = "c-neus"


def _macaulay(candidate_id: str = MACAULAY_ID, title: str = "The Way Things Work Now", **extra: Any) -> dict[str, Any]:
    return book(candidate_id, title, MACAULAY, first_year=2016, **extra)


def _neus() -> dict[str, Any]:
    return book(NEUS_ID, "24 Hours at the Capitol", NEUS, first_year=2025)


def _wikidata(english: str, label: str) -> str:
    """A Wikidata search answered in Russian, in the recorded shape: one hit with a Russian label."""
    hit = {
        "id": "Q1",
        "display": {"label": {"value": label, "language": "ru"}},
        "match": {"type": "label", "language": "en", "text": english},
    }
    return json.dumps({"searchinfo": {"search": english}, "search": [hit], "success": 1}, ensure_ascii=False)


def _macaulay_answers(source: str, target: str) -> str:
    """Wikidata's «Маколей», and the State Library's recorded answers under both spellings."""
    if source == SOURCE_WIKIDATA:
        return _wikidata(MACAULAY, "Дэвид Маколей")
    if source == SOURCE_RSL:
        spelling = "makolei" if "Маколей" in target else "makoli" if "Маколи" in target else ""
        return (
            (FIXTURES / f"macaulay.rsl-author-{spelling}.json").read_text(encoding="utf-8") if spelling else RSL_EMPTY
        )
    return EMPTY_ANSWERS[source]


def _neus_fetcher() -> FakeFetcher:
    # Wikidata gives Nora Neus no Russian label (recorded 2026-11-21); both catalogues answer empty.
    return FakeFetcher(recorded("24-hours-capitol", rsl=RSL_EMPTY, litres=LITRES_EMPTY))


# ── A wrong Wikidata spelling is followed by a proposed one ─────────────


def test_the_proposed_spelling_finds_the_editions_the_wikidata_spelling_misses(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_macaulay()])
    fetcher = FakeFetcher(_macaulay_answers)
    proposer = FakeProposer({MACAULAY: ["Дэвид Маколи"]})

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"}),
        proposer=proposer,
        enabled_sources=PILOT_SOURCES,
    )

    record = history(state_dir)[0]
    edition = record["russian_edition"]
    assert edition["status"] == "confirmed"
    assert edition["russian_title"].startswith("Как все устроено сегодня")
    assert edition["evidence_url"] == "https://search.rsl.ru/ru/record/01008664227"
    # Wikidata's spelling first, then the proposed one.
    assert fetcher.asked(SOURCE_RSL) == ["author:(Маколей Дэвид)", "author:(Маколи Дэвид)"]
    # The spelling that found the edition is the one stored, not Wikidata's.
    assert record["russian_author_name"] == "Дэвид Маколи"
    assert (result["author_spellings_proposed"], result["found_by_proposed_spelling"]) == (1, 1)
    assert result["confirmed"] == 1


def test_a_stored_wikidata_spelling_is_tried_first_and_the_proposed_one_finds_the_editions(tmp_path):
    # As on the real record: Wikidata's «Маколей» was stored on an earlier night.
    state_dir, output_dir = workspace(tmp_path, [_macaulay(russian_author_name="Дэвид Маколей")])
    fetcher = FakeFetcher(_macaulay_answers)
    proposer = FakeProposer({MACAULAY: ["Дэвид Маколи"]})

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"}),
        proposer=proposer,
        enabled_sources=PILOT_SOURCES,
    )

    record = history(state_dir)[0]
    assert proposer.calls == [[MACAULAY]]
    # The stored name spares Wikidata and is tried first; the proposed spelling finds the edition.
    assert fetcher.asked(SOURCE_WIKIDATA) == []
    assert fetcher.asked(SOURCE_RSL) == ["author:(Маколей Дэвид)", "author:(Маколи Дэвид)"]
    assert record["russian_edition"]["status"] == "confirmed"
    assert record["russian_edition"]["evidence_url"] == "https://search.rsl.ru/ru/record/01008664227"
    assert (result["confirmed"], result["found_by_proposed_spelling"]) == (1, 1)
    # The author name is fill-only: a stored name that is the author's is never replaced.
    assert record["russian_author_name"] == "Дэвид Маколей"


def test_a_proposed_spelling_that_finds_editions_but_confirms_none_is_not_counted_as_found(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_macaulay()])
    fetcher = FakeFetcher(_macaulay_answers)

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=FakeMatcher(),
        proposer=FakeProposer({MACAULAY: ["Дэвид Маколи"]}),
        enabled_sources=PILOT_SOURCES,
    )

    # The editions were listed under «Маколи», but the model named none of them.
    assert fetcher.asked(SOURCE_RSL) == ["author:(Маколей Дэвид)", "author:(Маколи Дэвид)"]
    assert (result["confirmed"], result["found_by_proposed_spelling"]) == (0, 0)
    assert history(state_dir)[0].get("russian_author_name") == "Дэвид Маколей"


def test_a_spelling_that_lists_only_a_summary_does_not_stop_the_search(tmp_path):
    # The stored spelling lists only a «key ideas» summary credited to the author; the proposed one the translation.
    state_dir, output_dir = workspace(tmp_path, [_macaulay(russian_author_name="Дэвид Маколей")])
    summary = litres_answer(
        {"title": "Ключевые идеи книги: Как все устроено сегодня. Дэвид Маколей", "authors": ["Дэвид Маколей"]}
    )

    def answers(source: str, target: str) -> str:
        if source == SOURCE_LITRES and "Маколей" in unquote_plus(target):
            return summary
        return _macaulay_answers(source, target)

    fetcher = FakeFetcher(answers)
    matcher = FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"})

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=matcher,
        proposer=FakeProposer({MACAULAY: ["Дэвид Маколи"]}),
        enabled_sources=PILOT_SOURCES,
    )

    assert fetcher.asked(SOURCE_RSL) == ["author:(Маколей Дэвид)", "author:(Маколи Дэвид)"]
    (item,) = matcher.calls[0]
    assert not any(entry["title"].startswith("Ключевые идеи") for entry in item["russian_titles"])
    record = history(state_dir)[0]
    assert record["russian_edition"]["status"] == "confirmed"
    assert record["russian_edition"]["russian_author"] == "Дэвид Маколи"
    assert (result["confirmed"], result["found_by_proposed_spelling"]) == (1, 1)


def test_without_a_proposer_the_wikidata_spelling_alone_finds_nothing(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_macaulay()])
    fetcher = FakeFetcher(_macaulay_answers)

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"}),
        enabled_sources=PILOT_SOURCES,
    )

    assert fetcher.asked(SOURCE_RSL) == ["author:(Маколей Дэвид)"]
    assert history(state_dir)[0]["russian_edition"]["status"] == "no_find"
    assert (result["confirmed"], result["found_by_proposed_spelling"]) == (0, 0)


# ── An author with no Wikidata label ─────────────────────────────────────


def test_an_author_without_a_wikidata_label_is_searched_under_the_proposed_spelling_and_completed(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_neus()])
    fetcher = _neus_fetcher()

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=FakeMatcher(),
        proposer=FakeProposer({NEUS: ["Нора Ньюс"]}),
        enabled_sources=PILOT_SOURCES,
    )

    record = history(state_dir)[0]
    assert fetcher.asked(SOURCE_RSL) == ["author:(Ньюс Нора)"]
    assert len(fetcher.asked(SOURCE_LITRES)) == 1
    # Every catalogue answered for the spelling tried: a true absence, asked again after the retry interval.
    assert record["russian_edition"]["status"] == "no_find"
    assert record["russian_edition_lookup_date"] == TODAY
    assert (result["no_find"], result["not_completed"]) == (1, 0)
    # A spelling that found nothing is not stored.
    assert "russian_author_name" not in record
    assert (result["author_name_learned"], result["found_by_proposed_spelling"]) == (0, 0)


def test_without_a_proposer_an_author_without_a_wikidata_label_stays_not_completed(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_neus()])
    fetcher = _neus_fetcher()

    result = run(state_dir, output_dir, fetcher=fetcher, matcher=FakeMatcher(), enabled_sources=PILOT_SOURCES)

    assert fetcher.asked(SOURCE_RSL) == []
    assert "russian_edition" not in history(state_dir)[0]
    assert result["not_completed"] == 1


# ── The name guard ───────────────────────────────────────────────────────


def test_a_proposed_spelling_of_another_name_is_never_queried(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_neus()])
    fetcher = _neus_fetcher()

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=FakeMatcher(),
        # Another surname; the right surname with another given name; Latin script.
        proposer=FakeProposer({NEUS: ["Джон Смит", "Анна Ньюс"]}),
        enabled_sources=PILOT_SOURCES,
    )

    assert fetcher.asked(SOURCE_RSL) == [] and fetcher.asked(SOURCE_LITRES) == []
    assert (result["author_spellings_proposed"], result["author_spellings_rejected"]) == (0, 2)
    assert result["not_completed"] == 1


@pytest.mark.parametrize(
    ("proposed", "kept"),
    [
        (["Дэвид Маколи", "Дэвид  Маколи", "Дэвид Маколей"], ["Дэвид Маколи", "Дэвид Маколей"]),
        (["David Macaulay", "Маколи, Дэвид (1946-)", ""], []),
        (["Маколи"], ["Маколи"]),
        (["Д. Маколи", "Д.Маколи"], ["Д. Маколи", "Д.Маколи"]),
        # Mixed scripts: a Latin given name or surname with a Cyrillic one.
        (["David Маколи", "Дэвид Macaulay"], []),
        # Combined alternatives, or more words than the Latin name, are not one name.
        (["Дэвид Маколей или Дэвид Маколи", "Дэвид Джон Маколи"], []),
    ],
)
def test_only_cyrillic_spellings_of_the_authors_name_are_accepted(proposed, kept):
    assert accepted_spellings(proposed, MACAULAY) == kept


def test_a_combined_alternative_is_never_queried_and_the_clean_spelling_is_stored(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_macaulay()])
    fetcher = FakeFetcher(_macaulay_answers)

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"}),
        proposer=FakeProposer({MACAULAY: ["Дэвид Маколей или Дэвид Маколи", "Дэвид Маколи"]}),
        enabled_sources=PILOT_SOURCES,
    )

    assert fetcher.asked(SOURCE_RSL) == ["author:(Маколей Дэвид)", "author:(Маколи Дэвид)"]
    assert (result["author_spellings_proposed"], result["author_spellings_rejected"]) == (1, 1)
    record = history(state_dir)[0]
    assert record["russian_edition"]["status"] == "confirmed"
    assert record["russian_author_name"] == "Дэвид Маколи"


def test_the_spellings_tried_are_distinct_and_at_most_three():
    from autoscout.russian_edition_completion import _spellings

    assert _spellings("", "Дэвид Маколей", "Дэвид Маколей", "дэвид маколёй", "Дэвид Маколи", "Дэвид Макалей") == [
        "Дэвид Маколей",
        "Дэвид Маколи",
        "Дэвид Макалей",
    ]


# ── A failed spelling call changes nothing ───────────────────────────────


@pytest.mark.parametrize(
    "proposer",
    [
        FakeProposer(result=None),
        FakeProposer(raises=RuntimeError("the model client broke")),
        FakeProposer(result=["Нора Ньюс"]),
    ],
    ids=["no-answer", "raises", "malformed"],
)
def test_a_failed_spelling_call_leaves_the_pass_as_it_is_without_one(tmp_path, proposer):
    (tmp_path / "without").mkdir()
    (tmp_path / "with").mkdir()
    without_dir, without_out = workspace(tmp_path / "without", [_neus(), _macaulay()])
    with_dir, with_out = workspace(tmp_path / "with", [_neus(), _macaulay()])
    without_fetcher, with_fetcher = FakeFetcher(_macaulay_answers), FakeFetcher(_macaulay_answers)

    without = run(
        without_dir, without_out, fetcher=without_fetcher, matcher=FakeMatcher(), enabled_sources=PILOT_SOURCES
    )
    failed = run(
        with_dir,
        with_out,
        fetcher=with_fetcher,
        matcher=FakeMatcher(),
        proposer=proposer,
        enabled_sources=PILOT_SOURCES,
    )

    assert [sorted(authors) for authors in proposer.calls] == [sorted([NEUS, MACAULAY])]
    assert with_fetcher.requests == without_fetcher.requests
    assert history(with_dir) == history(without_dir)
    assert failed["author_spelling_unavailable"] == 1
    spelling_counts = {"author_spellings_proposed", "author_spellings_rejected", "author_spelling_unavailable"}
    assert {key: value for key, value in failed.items() if key not in spelling_counts} == {
        key: value for key, value in without.items() if key not in spelling_counts
    }


@pytest.mark.parametrize(
    ("answer", "unavailable"),
    [({}, 1), ({"Somebody Else": ["Кто-то"]}, 1), ({NEUS: []}, 0)],
    ids=["empty", "names-changed", "explicit-empty-list"],
)
def test_an_answer_naming_none_of_the_authors_asked_is_unavailable(tmp_path, answer, unavailable):
    state_dir, output_dir = workspace(tmp_path, [_neus()])

    result = run(
        state_dir,
        output_dir,
        fetcher=_neus_fetcher(),
        matcher=FakeMatcher(),
        proposer=FakeProposer(result=answer),
        enabled_sources=PILOT_SOURCES,
    )

    assert result["author_spelling_unavailable"] == unavailable
    assert (result["author_spellings_proposed"], result["not_completed"]) == (0, 1)


# ── LiveLib evidence survives another spelling ──────────────────────────


def test_a_livelib_result_is_kept_when_a_proposed_spelling_finds_another_book(tmp_path):
    walker = book("c-walker-w", "Sea Book", "William Walker")
    state_dir, output_dir = workspace(tmp_path, [walker])

    def answers(source: str, target: str) -> str:
        if source == "livelib":
            return livelib_page(("Книга о море", "Вильям Уолкер", "/book/1-kniga-o-more"))
        if source == SOURCE_LITRES and "Уильям" in unquote_plus(target):
            return litres_answer({"title": "Другая книга", "authors": ["Уильям Уолкер"]})
        return EMPTY_ANSWERS[source]

    fetcher = FakeFetcher(answers)
    matcher = FakeMatcher({"c-walker-w": "Книга о море"})

    result = run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=matcher,
        proposer=FakeProposer({"William Walker": ["Уильям Уолкер"]}),
    )

    # LiveLib's «Вильям» found nothing in the catalogues; the proposed «Уильям» found another book.
    assert len(fetcher.asked(SOURCE_LITRES)) == 2
    (item,) = matcher.calls[0]
    assert [entry["title"] for entry in item["russian_titles"]] == ["Другая книга", "Книга о море"]
    edition = history(state_dir)[0]["russian_edition"]
    assert edition["status"] == "unconfirmed"
    assert edition["russian_author"] == "Вильям Уолкер"
    assert (result["unconfirmed"], result["found_by_proposed_spelling"]) == (1, 0)


# ── What the model sees ──────────────────────────────────────────────────


def test_the_proposer_is_given_each_needed_latin_author_once_per_pass(tmp_path):
    clear = book("c-clear", "Atomic Habits", "James Clear", russian_author_name="Джеймс Клир")
    others = [book(f"c-{index}", f"Book {index}", f"Author Number{index}") for index in range(7)]
    later = _macaulay("c-macaulay-later", "The Way We Work")
    records = [_macaulay(), _neus(), _macaulay("c-macaulay-2", "Castle"), clear, *others, later]
    state_dir, output_dir = workspace(tmp_path, records)
    proposer = FakeProposer()

    run(state_dir, output_dir, fetcher=FakeFetcher(EMPTY_ANSWERS), matcher=FakeMatcher(), proposer=proposer)

    # The first batch's distinct first authors, a stored name or not; the eleventh book's author was asked already.
    (asked,) = proposer.calls
    assert sorted(asked) == sorted([MACAULAY, NEUS, "James Clear", *(f"Author Number{index}" for index in range(7))])


def test_only_first_authors_written_in_latin_script_go_to_the_proposer(tmp_path):
    records = [
        book("c-murakami", "Kafka on the Shore", "村上春樹"),
        book("c-kim", "Some Book", "김영하"),
        book("c-cyrillic", "Another Book", "Ли Сын"),
        book("c-han", "The Vegetarian", "Han Kang"),
        book("c-kierkegaard", "Either/Or", "Søren Kierkegaard"),
    ]
    state_dir, output_dir = workspace(tmp_path, records)
    proposer = FakeProposer()

    run(state_dir, output_dir, fetcher=FakeFetcher(EMPTY_ANSWERS), matcher=FakeMatcher(), proposer=proposer)

    (asked,) = proposer.calls
    assert sorted(asked) == ["Han Kang", "Søren Kierkegaard"]


class _Runner:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.files: dict[str, Any] = {}

    def __call__(self, command: list[str], **kwargs: Any) -> Any:
        isolated = Path(command[command.index("-C") + 1])
        self.files = {path.name: json.loads(path.read_text(encoding="utf-8")) for path in isolated.glob("*.json")}
        response_path = Path(command[command.index("--output-last-message") + 1])
        response_path.write_text(json.dumps(self.outcome, ensure_ascii=False), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


@pytest.mark.usefixtures("pin_on_codex_cli")
def test_the_codex_proposer_sends_only_the_author_names_and_reads_a_schema_valid_answer():
    answer = {
        "authors": [
            {"author": MACAULAY, "spellings": ["Дэвид Маколи", "Дэвид Маколей", "Давид Макаулай"]},
            {"author": "Somebody Else", "spellings": ["Кто-то"]},
        ]
    }
    runner = _Runner(answer)
    proposer = CodexAuthorSpellingProposer(runner=runner, model="", reasoning_effort="")

    proposals = proposer.propose([MACAULAY, NEUS], timeout=60.0)

    assert proposals == {MACAULAY: ["Дэвид Маколи", "Дэвид Маколей"]}
    # The model's input is the list of Latin names and nothing else.
    assert runner.files == {"authors.json": [MACAULAY, NEUS], "response-schema.json": SPELLING_RESPONSE_SCHEMA}


@pytest.mark.usefixtures("pin_on_codex_cli")
@pytest.mark.parametrize(
    "answer",
    [
        {"authors": [{"author": MACAULAY, "spellings": "Дэвид Маколи"}]},
        {"authors": [{"author": MACAULAY, "spellings": []}, {"author": MACAULAY, "spellings": []}]},
        {"spellings": []},
    ],
)
def test_the_codex_proposer_answers_none_on_a_malformed_answer(answer):
    proposer = CodexAuthorSpellingProposer(runner=_Runner(answer), model="", reasoning_effort="")

    assert proposer.propose([MACAULAY], timeout=60.0) is None


# ── The budget ───────────────────────────────────────────────────────────


class _TimingOutProposer(FakeProposer):
    """A spelling call that uses its whole timeout and gives no answer."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__(result=None)
        self.clock = clock

    def propose(self, authors: Any, *, timeout: float) -> Any:
        self.clock.now += timeout
        return super().propose(authors, timeout=timeout)


def test_the_proposer_is_not_called_without_its_floor_beyond_the_reserve_and_the_lookups_go_on(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_macaulay()])
    fetcher = FakeFetcher(_macaulay_answers)
    proposer = FakeProposer({MACAULAY: ["Дэвид Маколи"]})

    run(
        state_dir,
        output_dir,
        fetcher=fetcher,
        matcher=FakeMatcher(),
        proposer=proposer,
        enabled_sources=PILOT_SOURCES,
        budget_seconds=MIN_SPELLING_SECONDS + SPELLING_RESERVE_SECONDS - 1.0,
    )

    assert proposer.calls == []
    assert fetcher.asked(SOURCE_RSL) == ["author:(Маколей Дэвид)"]


def test_with_little_time_left_the_spelling_call_yields_to_the_catalogues_and_the_match(tmp_path):
    # 85 seconds left, two catalogue requests of 11 seconds each: the book still confirms.
    state_dir, output_dir = workspace(tmp_path, [_macaulay(russian_author_name="Дэвид Маколи")])
    clock = FakeClock()
    proposer = _TimingOutProposer(clock)

    result = run(
        state_dir,
        output_dir,
        fetcher=FakeFetcher(_macaulay_answers, clock=clock, step=11.0),
        matcher=FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"}),
        proposer=proposer,
        enabled_sources=(SOURCE_RSL, SOURCE_LITRES),
        budget_seconds=85.0,
        clock=clock,
    )

    assert proposer.calls == []
    assert clock.now == 22.0
    assert (result["confirmed"], result["budget_exhausted"]) == (1, 0)


def test_a_timed_out_spelling_call_leaves_the_reserve_for_the_lookups_and_the_match(tmp_path):
    # The stored spelling finds the edition; the spelling call takes all the time it is given.
    state_dir, output_dir = workspace(tmp_path, [_macaulay(russian_author_name="Дэвид Маколи")])
    clock = FakeClock()
    proposer = _TimingOutProposer(clock)
    matcher = FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"})
    budget = MIN_SPELLING_SECONDS + SPELLING_RESERVE_SECONDS + 10.0
    assert budget - SPELLING_RESERVE_SECONDS < SPELLING_CALL_TIMEOUT_SECONDS

    result = run(
        state_dir,
        output_dir,
        fetcher=FakeFetcher(_macaulay_answers),
        matcher=matcher,
        proposer=proposer,
        enabled_sources=PILOT_SOURCES,
        budget_seconds=budget,
        clock=clock,
    )

    assert proposer.timeouts == [budget - SPELLING_RESERVE_SECONDS]
    assert len(matcher.calls) == 1
    assert (result["confirmed"], result["budget_exhausted"], result["author_spelling_unavailable"]) == (1, 0, 1)


# ── The weekly stage and the command ─────────────────────────────────────


def test_the_weekly_stage_asks_its_proposer(tmp_path):
    state_dir, output_dir = workspace(tmp_path, [_macaulay()])
    clock = FakeClock()
    proposer = FakeProposer({MACAULAY: ["Дэвид Маколи"]})

    def answers(source: str, target: str) -> str:
        return LIVELIB_EMPTY if source == "livelib" else _macaulay_answers(source, target)

    stage = ProductionRussianEditionCompletionStage(
        fetcher_factory=lambda: FakeFetcher(answers),
        matcher_factory=lambda: FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"}),
        proposer_factory=lambda: proposer,
        monotonic=clock,
        sleeper=clock.sleep,
    )

    result = stage.complete(output_dir, state_dir, effective_date=TODAY)

    assert proposer.calls == [[MACAULAY]]
    assert result["found_by_proposed_spelling"] == 1
    assert by_id(state_dir)[MACAULAY_ID]["russian_edition"]["status"] == "confirmed"


def test_the_command_previews_with_the_proposer_and_prints_its_counts_without_writing(tmp_path, capsys, monkeypatch):
    state_dir, output_dir = workspace(tmp_path, [_macaulay()])
    monkeypatch.setattr("autoscout.cli.common.weekly_run_in_progress", lambda state_dir: False)
    monkeypatch.setattr(
        "autoscout.russian_edition_completion.LiveSourceFetcher", lambda: FakeFetcher(_macaulay_answers)
    )
    monkeypatch.setattr(
        "autoscout.russian_edition_completion.CodexSameWorkMatcher",
        lambda: FakeMatcher({MACAULAY_ID: "Как все устроено сегодня"}),
    )
    monkeypatch.setattr(
        "autoscout.russian_edition_completion.CodexAuthorSpellingProposer",
        lambda: FakeProposer({MACAULAY: ["Дэвид Маколи"]}),
    )
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    before = state_snapshot(state_dir)
    arguments = ["complete-russian-editions", "--state-dir", str(state_dir), "--output-dir", str(output_dir)]

    code = main([*arguments, "--run-date", TODAY, "--skip-source", "livelib"])
    output = capsys.readouterr().out

    assert code == 3
    assert state_snapshot(state_dir) == before
    assert "confirmed=1" in output
    assert "author_spellings_proposed=1" in output and "found_by_proposed_spelling=1" in output
    for text in ("Macaulay", "Маколи", "Как все"):
        assert text not in output

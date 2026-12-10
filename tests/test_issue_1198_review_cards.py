"""The review cards snapshot and its read side for a remote client (#1198)."""

from __future__ import annotations

import html
import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from state_store_support import seed_state

from autoscout import review_cards
from autoscout import review_rendering
from autoscout.__main__ import main
from autoscout.candidate_identity import candidate_id_for
from autoscout.html_review import _candidate_html
from autoscout.json_io import write_json
from autoscout.repository_root import repository_root
from autoscout.review_cards import CARD_FIELD_LABELS
from autoscout.review_cards import CARD_FIELDS
from autoscout.review_cards import CURSOR_INVALID
from autoscout.review_cards import CURSOR_STALE
from autoscout.review_cards import DEFAULT_PAGE_SIZE
from autoscout.review_cards import ID_WITH_OTHER_CRITERIA
from autoscout.review_cards import MAX_PAGE_SIZE
from autoscout.review_cards import NOT_FOUND
from autoscout.review_cards import OK
from autoscout.review_cards import PAGE_SIZE_INVALID
from autoscout.review_cards import REFUSED
from autoscout.review_cards import REVIEW_NOT_FOUND
from autoscout.review_cards import REVIEW_RENDERED_SINCE
from autoscout.review_cards import SEARCH_HAS_NO_WORDS
from autoscout.review_cards import SINCE_INVALID
from autoscout.review_cards import SNAPSHOT_MISSING
from autoscout.review_cards import SNAPSHOT_NOT_REBUILT
from autoscout.review_cards import SNAPSHOT_SCHEMA_UNKNOWN
from autoscout.review_cards import SNAPSHOT_UNREADABLE
from autoscout.review_cards import UNAVAILABLE
from autoscout.review_cards import CardFieldsMismatch
from autoscout.review_cards import CardQuery
from autoscout.review_cards import build_card
from autoscout.review_cards import build_snapshot
from autoscout.review_cards import read_cards
from autoscout.review_cards import rebuild_failure_path
from autoscout.review_cards import snapshot_path
from autoscout.review_cards import write_snapshot
from autoscout.review_dates import added_on_run_date_count
from autoscout.review_rendering import render_review
from autoscout.source_trial import TRIAL_SOURCES_FIELD
from autoscout.weekly_report import WeeklyReportStore

RUN_DATE = "2026-11-21"
RSL_URL = "https://search.rsl.ru/ru/record/01010101010"

# Values the review holds but never shows the editor; none may reach a card.
HIDDEN_VALUES = {
    "taste_notes": "TASTE-NOTE-SECRET",
    "narrative_classification": "NARRATIVE-SECRET",
    "feedback_dimensions": {"topic": "DIMENSION-SECRET"},
    "content_description": "ENGLISH-DESCRIPTION-SECRET",
}


def _record(key: str, title: str, authors: list[str], added: str, status: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "candidate_id": candidate_id_for(key),
        "identity_key": key,
        "title": title,
        "primary_authors": authors,
        "editor_status": status,
        "editor_note": "заметка редактора" if status else "",
        "first_seen_date": added,
        "last_seen_date": added,
        **extra,
    }


def _russian_edition() -> dict[str, Any]:
    return {
        "status": "confirmed",
        "russian_title": "Атомные привычки",
        "russian_author": "Джеймс Клир",
        "publisher": "Питер",
        "year": 2020,
        "isbn": "978-5-4461-1430-6",
        "evidence_url": RSL_URL,
        "sources": ["rsl"],
        "confidence": "medium",
        "checked_on": "2026-11-21",
    }


def _history(count: int = 0) -> list[dict[str, Any]]:
    records = [
        _record("ёлка|пётр зёрнов", "Ёлка и её тайны", ["Пётр Зёрнов"], "2026-11-21"),
        _record(
            "cafe|jose garcia",
            "Café Société",
            ["José García"],
            "2026-11-14",
            "reject",
            publisher="Anagrama",
            publication_year="2025",
            rights_deal="Права проданы в 5 стран",
            english_title="Society Café",
            english_author_display="Jose Garcia",
        ),
        _record(
            "atomic habits|james clear",
            "Atomic Habits",
            ["James Clear"],
            "2026-11-07",
            "interested",
            russian_edition=_russian_edition(),
            **HIDDEN_VALUES,
        ),
        _record("old book|sam writer", "Old Book", ["Sam Writer"], "2026-10-01"),
    ]
    records += [_record(f"filler {n}|ann filler", f"Filler {n}", ["Ann Filler"], "2026-11-21") for n in range(count)]
    return records


def _render(
    tmp_path: Path,
    *,
    fillers: int = 0,
    aliases: dict[str, Any] | None = None,
    history: list[dict[str, Any]] | None = None,
) -> tuple[Path, Path]:
    state_dir = tmp_path / "state"
    output_dir = tmp_path / "run"
    state_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    history = history if history is not None else _history(fillers)
    current = history[0]
    write_json(
        output_dir / "scouting-candidates.json",
        [
            {
                "candidate_id": current["candidate_id"],
                "identity_key": current["identity_key"],
                "title": current["title"],
                "primary_authors": current["primary_authors"],
                "update_delta": "new",
                "priority_label": "A",
                "independent_signal_count": 2,
                "source_evidence": [{"source_name": "Source", "source_url": "https://example.test/book"}],
            }
        ],
    )
    collections: dict[str, Any] = {"candidate_history": history}
    if aliases is not None:
        collections["candidate_identity_aliases"] = aliases
    seed_state(state_dir, **collections)
    write_json(
        output_dir / "run-summary.json", {"run_date": RUN_DATE, "operation_id": "op-1", "editor_facing_count": 1}
    )
    assert render_review(output_dir, state_dir) == 0
    return state_dir, output_dir


def _html_cards(output_dir: Path) -> dict[str, str]:
    """Each rendered card's markup, by its full Candidate ID."""
    page = (output_dir / "weekly-review.html").read_text(encoding="utf-8")
    cards = {}
    for match in re.finditer(r'<details class="cand[^"]*"[^>]*data-candidate-id="([^"]+)">(.*?)</details>', page, re.S):
        cards[match.group(1)] = match.group(0)
    return cards


def _leaf_strings(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [text for item in value.values() for text in _leaf_strings(item)]
    if isinstance(value, list):
        return [text for item in value for text in _leaf_strings(item)]
    return [value] if isinstance(value, str) and value else []


def _all_cards(state_dir: Path, **query: Any) -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    cursor = None
    while True:
        result = read_cards(state_dir, CardQuery(cursor=cursor, page_size=MAX_PAGE_SIZE, **query))
        assert result["status"] == OK, result
        cards += result["cards"]
        if not result["has_more"]:
            return cards
        cursor = result["next_cursor"]


def _detail_lines(html_card: str) -> dict[str, str]:
    """The labelled detail lines of one HTML card: label to the line's markup, entities decoded."""
    return {
        html.unescape(label): html.unescape(value)
        for label, value in re.findall(r"<dt>(.*?)</dt><dd>(.*?)</dd>", html_card, re.S)
    }


def _assert_card_is_the_html_card(
    card: dict[str, Any], html_card: str, *, unlinked_lines: frozenset[str] = frozenset()
) -> None:
    """Both ways: every card value is shown on the HTML card, and every labelled HTML line is in the card.

    A line in *unlinked_lines* shows only a link label because its URL is not
    one the HTML links; its card field is then empty.
    """
    shown = html.unescape(html_card)
    lines = _detail_lines(html_card)
    # The status code is the machine form of the label the card shows.
    not_on_page = {"editor_status", "decision_sent_not_applied"}
    for key, value in card.items():
        if key in not_on_page:
            continue
        for text in _leaf_strings(value):
            assert text in shown, (key, text)
        if key in CARD_FIELD_LABELS and _leaf_strings(value):
            label = CARD_FIELD_LABELS[key]
            assert label in lines, (key, label)
            for text in _leaf_strings(value):
                assert text in lines[label], (key, text)
    for label in lines:
        fields = [key for key, field_label in CARD_FIELD_LABELS.items() if field_label == label]
        assert fields, f"the HTML card line «{label}» has no card field"
        if label in unlinked_lines:
            assert "<a " not in lines[label], label
            continue
        assert any(_leaf_strings(card[key]) for key in fields), (label, fields)


# A review row with every line the HTML card can show.
_FULL_ROW: dict[str, Any] = {
    "idx": 7,
    "candidate_id": "candidate-0123456789abcdef01234567",
    "short_candidate_id": "01234567",
    "title": "La casa de papel",
    "authors": "Ana Autora",
    "english_title": "The Paper House",
    "english_title_kind": "sourced_published",
    "english_title_sources": ["https://example.test/english-title"],
    "english_author_display": "Ana Author",
    "publisher": "Anagrama",
    "publication_year": "2025",
    "first_seen_date": "2026-11-21",
    "last_material_change_date": "2026-11-20",
    "material_change_kind": "description",
    "archive_batch_label": "Архив Kirkus",
    "priority": "A",
    "fit_score": 0.71,
    "signal_count": "3",
    "signal_summary": "Три независимых сигнала",
    "why_entered": "Премия и продажа прав",
    "description": "Роман о доме из бумаги.",
    "description_status": "проверено",
    "description_depth_status": "короче нормы",
    "description_provenance_label": "Издатель и рецензия",
    "description_identity_note": "Совпадает с изданием",
    "description_stage_reason": "Нужна вторая проверка",
    "earlier_edition_decisions": ["Другое издание отклонено 2026-10-01"],
    "author_other_books": ["«El jardín de papel» — Не подходит (2026-09-20)"],
    "withheld_editions": ["La casa de papel (bolsillo)"],
    "rights_deal": "Права проданы в 5 стран",
    "rights_lead_only": True,
    "original_edition": {
        "is_translation": "yes",
        "translation_evidence_url": "https://example.test/translator",
        "status": "confirmed",
        "original_title": "Das Papierhaus",
        "original_language": "de",
        "language_confirmed": True,
        "original_first_published_year": 2019,
        "confirmation_url": "https://openlibrary.org/works/OL1W",
    },
    "russian_edition": _russian_edition(),
    # Ourhouse's rights request (#1241), a status with a short mark next to the title.
    "ourhouse_rights_request": {
        "status_id": "4",
        "status": "Права проданы",
        "status_date": "2026-10-02",
        "request_date": "2026-09-15",
    },
    # Ourhouse's catalogue in Housedb (#1240): a book the group already has, with a short mark next to the title.
    "ourhouse_catalogue": {
        "kind": "book",
        "checked_date": "2026-11-20",
        "russian_title": "Законы человеческой природы",
        "status_id": "04_Done",
        "publisher_id": "01_AP",
    },
    # How the book's rights holder has answered Ourhouse (#1257): the line the renderer puts on the row.
    "rights_holder_record": (
        "Penguin Random House: заявок со статусом «Проблемы» — 229, с обычным ответом — 38, "
        "из них сделок и предложений — 8 (заявки с марта 2022). Последняя заявка со статусом «Проблемы» — "
        "ноябрь 2026, последняя с обычным ответом — октябрь 2026, последняя со сделкой или предложением — "
        "сентябрь 2026. Данные [внутренняя база] на 28 ноября 2026."
    ),
    # The Amazon List Mark (#1323): one line a marketplace.
    "amazon_lists": [
        {
            "marketplace": "amazon.com",
            "identifier": "B0TESTBOOK",
            "rating": "4.6",
            "ratings_count": 12345,
            "rating_date": "2026-11-01",
            "last_seen": "2026-11-04",
            "positions": [
                {
                    "list_id": "biographies",
                    "category_number": 2,
                    "display_name": "Biographies & Memoirs",
                    "identifier": "B0TESTBOOK",
                    "snapshot_date": "2026-11-04",
                    "rank": 32,
                    "previous_snapshot_date": None,
                    "previous_rank": None,
                    "first_seen": "2026-11-04",
                    "weeks_on_list": 1,
                }
            ],
        },
        {
            "marketplace": "amazon.de",
            "identifier": "B0TESTBOOK",
            "rating": None,
            "ratings_count": None,
            "rating_date": None,
            "last_seen": "2026-10-20",
            "positions": [],
        },
    ],
    "work_age": {
        "status": "found",
        "first_publish_year": 2019,
        "edition_count": 3,
        "basis": "isbn",
        "source": "open_library",
        "source_url": "https://openlibrary.org/works/OL1W",
        "lookup_date": "2026-11-01",
    },
    "review_context": "Hard Rule R1 applied on 2026-10-01",
    "risk": "clear visible risk",
    "risk_category": "Russia/politics",
    "risk_scope": "book-content",
    "risk_comment": "Упоминает выборы",
    "risk_evidence_url": "https://example.test/risk",
    "prominence": "Бестселлер",
    "prominence_claim_type": "список",
    "prominence_evidence_url": "https://example.test/p1 | https://example.test/p2",
    "autobiographical_subject_context_warning": "Герой — реальное лицо",
    "source": "Source",
    "source_url": "https://example.test/book",
    TRIAL_SOURCES_FIELD: [{"name": "Source", "started_at": "2026-11-10", "window_weeks": 3}],
    "links": "https://example.test/a | https://example.test/b",
    "shop_url": "https://www.bookfinder.com/isbn/9780000000001/",
    "shop_isbn": "9780000000001",
    "iberlibro_url": "https://www.iberlibro.com/9780000000001",
    # A watched book, so the card also shows its return date (#1203).
    "editor_status": "maybe_watch",
    "editor_note": "заметка редактора",
    "editor_return_date": "2027-01-31",
}


# --- The snapshot holds what the card shows, and nothing else ---------------------


def test_every_card_value_is_shown_on_the_rendered_html_card(tmp_path: Path) -> None:
    state_dir, output_dir = _render(tmp_path)
    html_cards = _html_cards(output_dir)
    cards = _all_cards(state_dir)

    assert {card["candidate_id"] for card in cards} == set(html_cards)
    for card in cards:
        assert tuple(key for key in card if key != "decision_sent_not_applied") == CARD_FIELDS
        _assert_card_is_the_html_card(card, html_cards[card["candidate_id"]])


def test_a_card_with_every_line_matches_its_html_card_both_ways() -> None:
    row = dict(_FULL_ROW)
    # A review with a fit score shows the fit column on every card.
    html_card = _candidate_html(row, RUN_DATE, with_fit=True)
    card = build_card(row, RUN_DATE)
    _assert_card_is_the_html_card(card, html_card)
    # The row really exercises every conditional line of the card.
    assert set(_detail_lines(html_card)) == set(CARD_FIELD_LABELS.values())
    assert card["source_column"]["trial"] and card["source_column"]["flag"]
    assert card["russian_edition_mark"]
    assert card["ourhouse_rights_request_mark"]
    assert card["ourhouse_catalogue_mark"]
    assert card["rights_holder_record"]
    assert len(card["amazon_lists"]) == 2
    assert card["rights_lead"] == "Права купило: Anagrama"
    assert card["rights_lead_only"] is True
    assert card["risk_screening"] and card["risk_category"] and card["risk_reasoning"]


def test_a_url_the_html_card_does_not_link_is_not_exported_as_one() -> None:
    # The original and Russian editions are left out: their validators refuse such a URL.
    unlinkable = ["/relative/path", "javascript:alert(1)", "data:text/html,x", "ftp://example.test/f"]
    row = dict(_FULL_ROW)
    row["risk_evidence_url"] = unlinkable[0]
    row["source_url"] = unlinkable[1]
    row["english_title_sources"] = ["https://example.test/english-title", unlinkable[2]]
    row["prominence_evidence_url"] = f"https://example.test/p1 | {unlinkable[3]}"
    row["links"] = f"{unlinkable[0]} | https://example.test/b"
    row["shop_url"] = unlinkable[1]
    row["iberlibro_url"] = unlinkable[3]
    html_card = _candidate_html(row, RUN_DATE, with_fit=True)
    card = build_card(row, RUN_DATE)

    for text in _leaf_strings(card):
        assert text not in unlinkable, text
    assert card["risk_evidence_url"] == ""
    assert card["source"] == {"name": "Source", "url": "", "is_list_page": False}
    assert card["english_title_sources"] == ["https://example.test/english-title"]
    assert card["prominence_evidence_urls"] == ["https://example.test/p1"]
    assert card["links"] == ["https://example.test/b"]
    assert [link["url"] for link in card["shop_links"]] == ["", ""]
    _assert_card_is_the_html_card(card, html_card, unlinked_lines=frozenset({"Источник риска"}))


def test_a_line_the_card_does_not_show_leaves_its_field_empty() -> None:
    card = build_card({"candidate_id": "candidate-0123456789abcdef01234567", "title": "Bare"}, RUN_DATE)
    shown_always = {"candidate_id", "title", "risk_screening", "number", "new_in_latest_run"}
    for key, value in card.items():
        if key not in shown_always:
            assert value in ("", None, [], False), (key, value)


def test_a_rights_lead_without_a_named_buyer_is_still_a_rights_lead() -> None:
    # The HTML places it in the rights-leads tab; it has no «Права купило» line.
    row = {**_FULL_ROW, "publisher": ""}
    html_card = _candidate_html(row, RUN_DATE, with_fit=True)
    card = build_card(row, RUN_DATE)
    assert (card["rights_lead"], card["rights_lead_only"]) == ("", True)
    _assert_card_is_the_html_card(card, html_card)
    assert build_card({**row, "rights_lead_only": False}, RUN_DATE)["rights_lead_only"] is False


def test_a_card_builder_out_of_step_with_the_allowlist_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(review_cards, "CARD_FIELDS", (*CARD_FIELDS, "new_field"))
    with pytest.raises(CardFieldsMismatch):
        build_card(dict(_FULL_ROW), RUN_DATE)


def test_the_cards_flagged_new_in_latest_run_are_the_reviews_count_without_pending_archive_cards() -> None:
    def row(number: int, **extra: Any) -> dict[str, Any]:
        return {"candidate_id": f"candidate-{number:024x}", "title": f"Book {number}", **extra}

    archive = {"archive_batch": "pw-archive-2026", "archive_applied_date": RUN_DATE, "first_seen_date": "2025-03-01"}
    rows = [
        row(1, first_seen_date=RUN_DATE),
        row(2, archive_pending=True, **archive),
        row(3, archive_pending=False, **archive),
        row(4, first_seen_date="2026-11-14"),
    ]
    flags = [build_card(item, RUN_DATE)["new_in_latest_run"] for item in rows]
    assert flags == [True, False, True, False]
    assert sum(flags) == added_on_run_date_count(rows, RUN_DATE) == 2


def test_hidden_row_fields_never_reach_the_snapshot(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    text = snapshot_path(state_dir).read_text(encoding="utf-8")
    for value in _leaf_strings(HIDDEN_VALUES):
        assert value not in text
    for field in ("identity_key", "taste_notes", "narrative_classification", "feedback_dimensions", "risk"):
        assert f'"{field}"' not in text


def test_the_snapshot_header_names_the_run(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    snapshot = json.loads(snapshot_path(state_dir).read_text(encoding="utf-8"))
    assert snapshot["schema_version"] == 1
    assert snapshot["run_date"] == RUN_DATE
    assert snapshot["operation_id"] == "op-1"
    assert snapshot["card_count"] == len(snapshot["cards"]) == 4
    assert snapshot["written_at"]


def _review_files(output_dir: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(output_dir.iterdir()) if path.is_file()}


def test_a_failing_card_builder_never_fails_or_changes_the_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, output_dir = _render(tmp_path)
    first = snapshot_path(state_dir).read_bytes()
    assert read_cards(state_dir, CardQuery())["stale"] is False

    # The next render has a book more, and its card builder raises.
    history = _history(1)

    report_store = WeeklyReportStore(output_dir)
    in_transaction: list[bool] = []

    def broken(row: Any, run_date: str) -> dict[str, Any]:
        in_transaction.append(report_store.transaction_marker_path().is_file())
        raise KeyError("unexpected row shape")

    monkeypatch.setattr(review_cards, "build_card", broken)
    capsys.readouterr()
    state_dir, output_dir = _render(tmp_path, history=history)
    assert "review_cards_snapshot=failed (KeyError)" in capsys.readouterr().out
    # The builder ran inside the report transaction, which still completed.
    assert in_transaction == [True]
    assert not report_store.transaction_marker_path().exists()
    assert not report_store.transaction_in_progress()
    with_failure = _review_files(output_dir)
    assert snapshot_path(state_dir).read_bytes() == first

    # The old cards are still returned, flagged as an earlier render's.
    result = read_cards(state_dir, CardQuery())
    assert result["status"] == OK and len(result["cards"]) == 4
    assert (result["stale"], result["stale_reason"]) == (True, SNAPSHOT_NOT_REBUILT)

    # The same render without the failure writes the same review and clears the flag.
    monkeypatch.undo()
    state_dir, output_dir = _render(tmp_path, history=history)
    assert _review_files(output_dir) == with_failure
    result = read_cards(state_dir, CardQuery())
    assert (result["stale"], result["stale_reason"]) == (False, None)
    assert len(result["cards"]) == 5
    assert not rebuild_failure_path(snapshot_path(state_dir)).exists()


def test_a_render_that_could_not_rebuild_the_snapshot_marks_it_stale_even_with_the_same_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, output_dir = _render(tmp_path)
    review = _review_files(output_dir)

    def broken(path: Path, snapshot: dict[str, Any]) -> None:
        raise PermissionError("snapshot directory is read-only")

    # The same review again, say with only an ID redirect changed: the page
    # is byte-identical, so its digest alone cannot tell.
    monkeypatch.setattr(review_rendering, "write_snapshot", broken)
    capsys.readouterr()
    state_dir, output_dir = _render(tmp_path)
    assert "review_cards_snapshot=failed (PermissionError)" in capsys.readouterr().out
    assert _review_files(output_dir) == review
    marker = json.loads(rebuild_failure_path(snapshot_path(state_dir)).read_text(encoding="utf-8"))
    assert marker["error_type"] == "PermissionError" and marker["failed_at"]
    result = read_cards(state_dir, CardQuery())
    assert result["status"] == OK
    assert (result["stale"], result["stale_reason"]) == (True, SNAPSHOT_NOT_REBUILT)

    monkeypatch.undo()
    state_dir, _output_dir = _render(tmp_path)
    assert not rebuild_failure_path(snapshot_path(state_dir)).exists()
    assert read_cards(state_dir, CardQuery())["stale"] is False


def test_a_failure_marker_that_cannot_be_written_never_fails_the_render(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(review_rendering, "write_snapshot", broken)
    monkeypatch.setattr(review_cards, "_replace_whole", broken)
    capsys.readouterr()
    state_dir, _output_dir = _render(tmp_path)
    assert "review_cards_snapshot=failed (OSError)" in capsys.readouterr().out
    assert not rebuild_failure_path(snapshot_path(state_dir)).exists()


def test_a_snapshot_records_the_review_its_render_wrote_not_a_newer_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_build_snapshot = review_rendering.build_snapshot

    def overtaken(*args: Any, **kwargs: Any) -> dict[str, Any]:
        # Another render replaces the review between this render's write and its snapshot.
        kwargs["review_html"].write_text("<html>a newer render</html>", encoding="utf-8")
        return real_build_snapshot(*args, **kwargs)

    monkeypatch.setattr(review_rendering, "build_snapshot", overtaken)
    state_dir, _output_dir = _render(tmp_path)
    result = read_cards(state_dir, CardQuery())
    assert result["status"] == OK
    assert (result["stale"], result["stale_reason"]) == (True, REVIEW_RENDERED_SINCE)


def test_a_render_that_starts_while_another_writes_never_leaves_an_older_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_write_snapshot = review_rendering.write_snapshot
    overlapping: list[int] = []

    def overlapped(path: Path, snapshot: dict[str, Any]) -> None:
        # A second render of the same output directory runs to its end
        # before this render's snapshot is published.
        if not overlapping:
            overlapping.append(-1)
            state_dir = tmp_path / "state"
            seed_state(state_dir, candidate_history=_history(1))
            overlapping[0] = render_review(tmp_path / "run", state_dir)
        real_write_snapshot(path, snapshot)

    monkeypatch.setattr(review_rendering, "write_snapshot", overlapped)
    state_dir, output_dir = _render(tmp_path)
    # The second render could not write while the first held the report transaction.
    assert overlapping == [1]
    result = read_cards(state_dir, CardQuery())
    assert (result["stale"], result["stale_reason"]) == (False, None)
    assert {card["candidate_id"] for card in result["cards"]} == set(_html_cards(output_dir))


def test_a_snapshot_whose_review_is_gone_is_stale(tmp_path: Path) -> None:
    state_dir, output_dir = _render(tmp_path)
    (output_dir / "weekly-review.html").unlink()
    result = read_cards(state_dir, CardQuery())
    assert result["status"] == OK
    assert (result["stale"], result["stale_reason"]) == (True, REVIEW_NOT_FOUND)


def test_a_failed_render_leaves_the_previous_snapshot(tmp_path: Path) -> None:
    state_dir, output_dir = _render(tmp_path)
    before = snapshot_path(state_dir).read_bytes()
    (output_dir / "scouting-candidates.json").unlink()
    assert render_review(output_dir, state_dir) == 1
    assert snapshot_path(state_dir).read_bytes() == before


# --- By ID, by search, since a marker -----------------------------------------------


def test_by_full_and_short_id_case_insensitive(tmp_path: Path) -> None:
    state_dir, output_dir = _render(tmp_path)
    wanted = candidate_id_for("cafe|jose garcia")
    html_card = _html_cards(output_dir)[wanted]
    short = read_cards(state_dir, CardQuery(candidate_id=wanted))["cards"][0]["short_candidate_id"]
    assert f'<code class="cid">{short}</code>' in html_card
    for given in (wanted, wanted.upper(), wanted.removeprefix("candidate-"), short, short.upper()):
        result = read_cards(state_dir, CardQuery(candidate_id=given))
        assert result["status"] == OK
        assert [card["candidate_id"] for card in result["cards"]] == [wanted]
        assert result["cards"][0]["title"] in html_card
        assert result["cards"][0]["editor_status_label"] == "Не подходит"


def test_an_unknown_id_is_not_found(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    result = read_cards(state_dir, CardQuery(candidate_id="candidate-000000000000000000000000"))
    assert result["status"] == NOT_FOUND
    assert result["cards"] == []
    assert result["marker"] == RUN_DATE


def test_only_the_short_id_the_review_prints_names_a_card(tmp_path: Path) -> None:
    # The review prints a nine-character short ID: another identity in
    # Candidate History, now hidden, shares the last eight characters.
    row = {**_FULL_ROW, "short_candidate_id": _FULL_ROW["candidate_id"][-9:]}
    state_dir = _write_snapshot_of(tmp_path, [row])
    found = read_cards(state_dir, CardQuery(candidate_id=row["candidate_id"][-9:]))
    assert [card["candidate_id"] for card in found["cards"]] == [row["candidate_id"]]
    # A longer or shorter tail of the digest was printed for no card of this
    # review: it may be a hidden book's short ID from an older review.
    for given in (row["candidate_id"][-8:], row["candidate_id"][-12:]):
        result = read_cards(state_dir, CardQuery(candidate_id=given))
        assert (result["status"], result["cards"]) == (NOT_FOUND, []), given


def test_a_redirected_id_returns_the_surviving_card(tmp_path: Path) -> None:
    survivor = candidate_id_for("cafe|jose garcia")
    retired = candidate_id_for("cafe|jose garcia & co")
    aliases = {
        "version": 2,
        "aliases": {"cafe|jose garcia & co": retired},
        "candidates": {retired: {"candidate_id": retired, "redirect_to": survivor}},
        "redirects": {retired: survivor},
        "durable_merges": [],
    }
    state_dir, _output_dir = _render(tmp_path, aliases=aliases)
    result = read_cards(state_dir, CardQuery(candidate_id=retired))
    assert result["status"] == OK
    assert result["cards"][0]["candidate_id"] == survivor
    assert result["redirected_from"] == retired


def test_id_cannot_be_combined_with_other_criteria(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    result = read_cards(state_dir, CardQuery(candidate_id="abcdef12", search="book"))
    assert (result["status"], result["reason_code"]) == (REFUSED, ID_WITH_OTHER_CRITERIA)


@pytest.mark.parametrize(
    ("query", "title"),
    [
        ("елка", "Ёлка и её тайны"),
        ("ЁЛКА ее", "Ёлка и её тайны"),
        ("зернов", "Ёлка и её тайны"),
        ("cafe societe", "Café Société"),
        ("GARCÍA", "Café Société"),
        ("garcia jose", "Café Société"),
        ("атомные питер", "Atomic Habits"),
        ("harar", None),
        ("atom", "Atomic Habits"),
    ],
)
def test_search_ignores_case_yo_and_diacritics_in_both_scripts(tmp_path: Path, query: str, title: str | None) -> None:
    state_dir, output_dir = _render(tmp_path)
    result = read_cards(state_dir, CardQuery(search=query))
    assert result["status"] == OK
    assert [card["title"] for card in result["cards"]] == ([title] if title else [])
    html_cards = _html_cards(output_dir)
    for card in result["cards"]:
        assert card["title"] in html_cards[card["candidate_id"]]


@pytest.mark.parametrize(
    "query", ["unverified", "transliteration", "original", "published title", "machine translation"]
)
def test_search_never_matches_the_display_labels_of_english_title_or_author(tmp_path: Path, query: str) -> None:
    history = _history()
    # One English author is a transliteration, so both suffix kinds are on cards.
    history[2] = {**history[2], "english_author_display": "Dzheyms Klir"}
    state_dir, _output_dir = _render(tmp_path, history=history)
    cards = _all_cards(state_dir)
    assert any("(unverified)" in card["english_title"] for card in cards)
    assert any("(transliteration)" in card["english_author"] for card in cards)
    assert read_cards(state_dir, CardQuery(search=query))["cards"] == []
    # The English title and author themselves stay searchable.
    assert [card["title"] for card in read_cards(state_dir, CardQuery(search="society jose"))["cards"]] == [
        "Café Société"
    ]
    assert [card["title"] for card in read_cards(state_dir, CardQuery(search="dzheyms"))["cards"]] == ["Atomic Habits"]


def test_a_search_without_words_is_refused(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    result = read_cards(state_dir, CardQuery(search=" «—» "))
    assert (result["status"], result["reason_code"]) == (REFUSED, SEARCH_HAS_NO_WORDS)


def test_since_a_marker_returns_the_cards_of_that_day_and_later_and_combines_with_search(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    since = read_cards(state_dir, CardQuery(since="2026-11-08"))
    assert [card["date_added"] for card in since["cards"]] == ["2026-11-21", "2026-11-14"]
    assert since["marker"] == RUN_DATE
    on_the_day = read_cards(state_dir, CardQuery(since="2026-11-07"))
    assert [card["date_added"] for card in on_the_day["cards"]] == ["2026-11-21", "2026-11-14", "2026-11-07"]
    combined = read_cards(state_dir, CardQuery(since="2026-11-07", search="cafe"))
    assert [card["title"] for card in combined["cards"]] == ["Café Société"]


def test_a_second_run_on_the_marker_day_is_not_missed(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    marker = read_cards(state_dir, CardQuery())["marker"]
    # A second run the same day adds a book dated that day.
    state_dir, _output_dir = _render(tmp_path, history=_history(1))
    assert read_cards(state_dir, CardQuery())["marker"] == marker
    later = read_cards(state_dir, CardQuery(since=marker, undecided=True))
    assert [card["title"] for card in later["cards"]] == ["Ёлка и её тайны", "Filler 0"]


@pytest.mark.parametrize("since", ["2026-02-30", "2026-13-01", "21-11-2026", "yesterday"])
def test_a_since_that_is_not_a_calendar_date_is_refused(tmp_path: Path, since: str) -> None:
    state_dir, _output_dir = _render(tmp_path)
    result = read_cards(state_dir, CardQuery(since=since))
    assert (result["status"], result["reason_code"]) == (REFUSED, SINCE_INVALID)


def _write_snapshot_of(tmp_path: Path, rows: list[dict[str, Any]]) -> Path:
    state_dir = tmp_path / "state"
    review_html = tmp_path / "weekly-review.html"
    review_html.write_text("<html></html>", encoding="utf-8")
    snapshot = build_snapshot(
        rows,
        run_date=RUN_DATE,
        operation_id="op-1",
        redirects={},
        review_html=review_html,
        review_html_text="<html></html>",
    )
    write_snapshot(snapshot_path(state_dir), snapshot)
    return state_dir


def test_an_english_title_shown_only_on_the_original_line_is_searchable(tmp_path: Path) -> None:
    row = dict(_FULL_ROW)
    row["primary_authors"] = ["Ana Autora"]
    row["english_title_type"] = "sourced_published"
    row["english_title_provenance"] = {
        "kind": "sourced_published",
        "research_sources": ["https://example.test/english-title"],
        "mapping": {
            "original_title": "La casa de papel",
            "original_authors": ["Ana Autora"],
            "published_title": "The Paper House",
            "published_authors": ["Ana Autora"],
        },
    }
    row["original_edition"] = {
        **_FULL_ROW["original_edition"],
        "original_title": "The Paper House",
        "original_language": "en",
    }
    html_card = _candidate_html(row, RUN_DATE, with_fit=True)
    # The English-title line is left out as a repeat of the original's title.
    assert "Английское название" not in _detail_lines(html_card)
    state_dir = _write_snapshot_of(tmp_path, [row])
    result = read_cards(state_dir, CardQuery(search="paper house"))
    assert [card["candidate_id"] for card in result["cards"]] == [row["candidate_id"]]
    assert result["cards"][0]["english_title"] == ""
    _assert_card_is_the_html_card(result["cards"][0], html_card)


def test_no_criterion_lists_the_newest_first_and_undecided_filters(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    newest = read_cards(state_dir, CardQuery())
    assert [card["date_added"] for card in newest["cards"]] == ["2026-11-21", "2026-11-14", "2026-11-07", "2026-10-01"]
    undecided = read_cards(state_dir, CardQuery(undecided=True))
    assert [card["title"] for card in undecided["cards"]] == ["Ёлка и её тайны", "Old Book"]
    assert all(card["editor_status"] == "" for card in undecided["cards"])


# --- Paging -----------------------------------------------------------------------------


def test_a_page_never_exceeds_the_maximum_and_the_cursor_visits_every_match_once(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path, fillers=45)
    first = read_cards(state_dir, CardQuery())
    assert len(first["cards"]) == DEFAULT_PAGE_SIZE
    assert first["total"] == 49
    assert first["has_more"] is True

    big = read_cards(state_dir, CardQuery(page_size=500))
    assert len(big["cards"]) == MAX_PAGE_SIZE
    assert big["page_size_clamped_to"] == MAX_PAGE_SIZE

    seen = []
    cursor = None
    while True:
        page = read_cards(state_dir, CardQuery(page_size=7, cursor=cursor, search="filler"))
        assert len(page["cards"]) <= 7
        seen += [card["candidate_id"] for card in page["cards"]]
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        cursor = page["next_cursor"]
    assert len(seen) == len(set(seen)) == 45


def test_a_cursor_of_another_query_or_an_older_render_is_refused(tmp_path: Path) -> None:
    state_dir, output_dir = _render(tmp_path, fillers=15)
    cursor = read_cards(state_dir, CardQuery())["next_cursor"]
    other = read_cards(state_dir, CardQuery(search="filler", cursor=cursor))
    assert (other["status"], other["reason_code"]) == (REFUSED, CURSOR_INVALID)
    garbage = read_cards(state_dir, CardQuery(cursor="!!not-a-cursor"))
    assert (garbage["status"], garbage["reason_code"]) == (REFUSED, CURSOR_INVALID)

    assert render_review(output_dir, state_dir) == 0
    stale = read_cards(state_dir, CardQuery(cursor=cursor))
    assert (stale["status"], stale["reason_code"]) == (REFUSED, CURSOR_STALE)


@pytest.mark.parametrize("page_size", ["many", "0", "-3", "2.5", ""])
def test_a_page_size_that_is_not_a_positive_whole_number_is_refused_as_json(
    tmp_path: Path, page_size: str, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, _output_dir = _render(tmp_path)
    capsys.readouterr()
    assert main(["review-cards", "--state-dir", str(state_dir), "--page-size", page_size]) == 2
    printed = json.loads(capsys.readouterr().out)
    assert (printed["status"], printed["reason_code"]) == (REFUSED, PAGE_SIZE_INVALID)


@pytest.mark.parametrize(
    "page_size",
    ["9" * 5000, "+" + "0" * 4999 + "21", " 00000000000000000000000000020 "],
    ids=["5000-nines", "zero-padded-21", "zero-padded-20"],
)
def test_a_page_size_of_any_length_is_decided_without_converting_it(
    tmp_path: Path, page_size: str, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, _output_dir = _render(tmp_path, fillers=25)
    capsys.readouterr()
    assert main(["review-cards", "--state-dir", str(state_dir), "--page-size", page_size]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert (printed["status"], printed["page_size"], len(printed["cards"])) == (OK, MAX_PAGE_SIZE, MAX_PAGE_SIZE)
    assert printed.get("page_size_clamped_to", MAX_PAGE_SIZE) == MAX_PAGE_SIZE


def test_a_very_long_negative_page_size_is_refused(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    result = read_cards(state_dir, CardQuery(page_size="-" + "9" * 5000))
    assert (result["status"], result["reason_code"]) == (REFUSED, PAGE_SIZE_INVALID)


def test_a_cursor_does_not_depend_on_spaces_around_since(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path, fillers=15)
    first = read_cards(state_dir, CardQuery(since=" 2026-11-01 "))
    second = read_cards(state_dir, CardQuery(since="2026-11-01", cursor=first["next_cursor"]))
    assert second["status"] == OK
    seen = [card["candidate_id"] for card in first["cards"] + second["cards"]]
    assert len(seen) == len(set(seen)) == first["total"]


def test_id_answers_carry_the_same_paging_fields_as_list_answers(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    wanted = candidate_id_for("cafe|jose garcia")
    listed = read_cards(state_dir, CardQuery(page_size=50))
    found = read_cards(state_dir, CardQuery(candidate_id=wanted, page_size=50))
    missing = read_cards(state_dir, CardQuery(candidate_id="candidate-" + "0" * 24, page_size=50))
    assert (found["status"], missing["status"]) == (OK, NOT_FOUND)
    paging = ("total", "page_size", "page_size_clamped_to", "has_more", "next_cursor")
    for answer in (listed, found, missing):
        assert set(paging) <= set(answer), answer
        assert (answer["page_size"], answer["page_size_clamped_to"]) == (MAX_PAGE_SIZE, MAX_PAGE_SIZE)
    assert set(found) == set(listed)
    default = read_cards(state_dir, CardQuery(candidate_id=wanted))
    assert default["page_size"] == DEFAULT_PAGE_SIZE and "page_size_clamped_to" not in default


# --- The "sent, not yet applied" hook --------------------------------------------------


def test_a_card_with_a_pending_decision_is_marked_only_through_the_hook(tmp_path: Path) -> None:
    state_dir, _output_dir = _render(tmp_path)
    wanted = candidate_id_for("old book|sam writer")
    without = read_cards(state_dir, CardQuery())
    assert not any(card["decision_sent_not_applied"] for card in without["cards"])

    marked = read_cards(state_dir, CardQuery(), pending_decisions=lambda: {wanted})
    assert {card["candidate_id"] for card in marked["cards"] if card["decision_sent_not_applied"]} == {wanted}


# --- Missing or unusable snapshots ----------------------------------------------------


def test_a_missing_or_unusable_snapshot_is_a_reason_code(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert read_cards(state_dir, CardQuery()) == {"status": UNAVAILABLE, "reason_code": SNAPSHOT_MISSING}
    path = snapshot_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert read_cards(state_dir, CardQuery())["reason_code"] == SNAPSHOT_UNREADABLE
    path.write_text(json.dumps({"schema_version": 99, "cards": []}), encoding="utf-8")
    assert read_cards(state_dir, CardQuery())["reason_code"] == SNAPSHOT_SCHEMA_UNKNOWN
    path.write_bytes(b'{"schema_version": 1, "cards": ["\xff\xfe"]}')
    assert read_cards(state_dir, CardQuery()) == {"status": UNAVAILABLE, "reason_code": SNAPSHOT_UNREADABLE}


@pytest.mark.parametrize("field", ["original_edition", "russian_edition", "source", "source_column"])
def test_a_snapshot_with_a_malformed_nested_field_is_unreadable(
    tmp_path: Path, field: str, capsys: pytest.CaptureFixture[str]
) -> None:
    state_dir, _output_dir = _render(tmp_path)
    path = snapshot_path(state_dir)
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    snapshot["cards"][0][field] = "not an object"
    path.write_text(json.dumps(snapshot), encoding="utf-8")
    capsys.readouterr()
    assert main(["review-cards", "--state-dir", str(state_dir), "--search", "cafe"]) == 4
    assert json.loads(capsys.readouterr().out) == {"status": UNAVAILABLE, "reason_code": SNAPSHOT_UNREADABLE}


# --- Read-only, no State Store, clean Git -----------------------------------------------


def test_state_directories_whose_names_join_alike_get_separate_snapshots() -> None:
    nested = repository_root() / "runs" / "editor" / "preview"
    joined = repository_root() / "runs" / "editor--preview"
    assert snapshot_path(nested) != snapshot_path(joined)
    # The readable name stays at the front of the file name.
    assert snapshot_path(joined).name.startswith("runs--editor--preview-")
    assert snapshot_path(nested) == snapshot_path(repository_root() / "runs" / "editor" / ".." / "editor" / "preview")


def test_a_state_directory_outside_the_repository_names_its_digest_once(tmp_path: Path) -> None:
    name = snapshot_path(tmp_path / "state").name
    digest = name.removesuffix(".json").rsplit("-", 1)[1]
    assert name.count(digest) == 1
    assert snapshot_path(tmp_path / "state") != snapshot_path(tmp_path / "other" / "state")


def _tree(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def test_reading_needs_no_state_store_and_writes_nothing(tmp_path: Path) -> None:
    state_dir, output_dir = _render(tmp_path)
    snapshot = snapshot_path(state_dir)
    # Remove the State Store entirely: the read side never looks at it.
    for path in sorted(state_dir.rglob("*"), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    state_dir.rmdir()
    before = _tree(tmp_path), _tree(snapshot.parent)
    result = read_cards(state_dir, CardQuery(search="cafe"))
    assert result["status"] == OK and len(result["cards"]) == 1
    assert (_tree(tmp_path), _tree(snapshot.parent)) == before
    assert not state_dir.exists()


def test_a_render_in_a_repository_leaves_git_status_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    root = Path(__file__).resolve().parents[1]
    (repository / ".gitignore").write_bytes((root / ".gitignore").read_bytes())
    git = ["git", "-C", str(repository), "-c", "user.name=t", "-c", "user.email=t@example.test"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", ".gitignore"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    monkeypatch.setenv("AUTOSCOUT_REVIEW_CARDS_DIR", str(repository / "data" / "review-cards"))

    state_dir, _output_dir = _render(tmp_path)

    assert snapshot_path(state_dir).is_file()
    assert snapshot_path(state_dir).is_relative_to(repository)
    status = subprocess.run([*git, "status", "--porcelain", "--ignored=no"], capture_output=True, text=True, check=True)
    assert status.stdout == ""


# --- The command ---------------------------------------------------------------------


def test_command_prints_json_and_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state_dir, _output_dir = _render(tmp_path)
    capsys.readouterr()
    assert main(["review-cards", "--state-dir", str(state_dir), "--search", "cafe", "--page-size", "3"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == OK and printed["cards"][0]["title"] == "Café Société"

    assert main(["review-cards", "--state-dir", str(state_dir), "--id", "candidate-" + "0" * 24]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == NOT_FOUND

    assert main(["review-cards", "--state-dir", str(state_dir), "--search", "—"]) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == SEARCH_HAS_NO_WORDS

    assert main(["review-cards", "--state-dir", str(tmp_path / "elsewhere")]) == 4
    assert json.loads(capsys.readouterr().out)["reason_code"] == SNAPSHOT_MISSING

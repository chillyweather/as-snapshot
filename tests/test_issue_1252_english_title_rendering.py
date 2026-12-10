"""An English rendering for books from deterministic non-English collectors (issue #1252).

The Nonfiction.fr collector has no model, so its books carried no English
title. The original-edition completion pass asks its proposal model for an
English rendering of the edition's title, in the same call, for a book that
has none.
"""

from __future__ import annotations

import copy
import json
import subprocess
from datetime import date
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from state_store_support import read_state
from state_store_support import seed_state

from autoscout.html_review import build_html_review
from autoscout.original_edition import STATUS_CONFIRMED
from autoscout.original_edition import STATUS_NOT_FOUND
from autoscout.original_edition import build_original_edition
from autoscout.original_edition import confirm_original
from autoscout.original_edition import validate_original_edition
from autoscout.original_edition import validate_proposal_response
from autoscout.original_edition_completion import ENGLISH_TITLE_LOOKUP_DATE_FIELD
from autoscout.original_edition_completion import LEARNED_FIELDS
from autoscout.original_edition_completion import PROPOSAL_CALL_TIMEOUT_SECONDS
from autoscout.original_edition_completion import PROPOSAL_RESPONSE_SCHEMA
from autoscout.original_edition_completion import RETRY_AFTER_DAYS
from autoscout.original_edition_completion import CodexOriginalTitleProposer
from autoscout.original_edition_completion import _merge_into_fresh
from autoscout.original_edition_completion import complete_originals
from autoscout.original_edition_completion import project_original_editions
from autoscout.original_edition_completion import run_original_edition_completion
from autoscout.review_rendering import _render_neutral_row
from autoscout.title_evidence import TITLE_TYPE_GENERATED_RENDERING
from autoscout.title_evidence import TITLE_TYPE_SOURCED_PUBLISHED
from autoscout.title_evidence import effective_title_kind
from autoscout.title_evidence import format_editor_english_title
from autoscout.title_evidence import is_valid_sourced_published_title

TODAY = "2026-11-27"
OL_PREFIX = "https://openlibrary.org/search.json"
OL_NO_DOCS = json.dumps({"docs": []})

# Book 3350 of the issue, as the Nonfiction.fr collector records it.
AUTODAFES_ID = "candidate-3350"
AUTODAFES_KEY = "autodafes ces livres qu on brule|jean-yves mollier"
AUTODAFES_TITLE = "Autodafés. Ces livres qu’on brûle"
AUTODAFES_AUTHORS = ["Jean-Yves Mollier"]
AUTODAFES_RENDERING = "Book Burnings: The Books We Burn"
NONFICTION_URL = "https://www.nonfiction.fr/article-0000-autodafes.htm"

ATHILL_ID = "candidate-001"
ATHILL_KEY = "ahora que se acerca el final|diana athill"
ATHILL_TITLE = "Ahora que se acerca el final"
OL_ENGLISH_DOCS = json.dumps(
    {
        "docs": [
            {
                "key": "/works/OL1W",
                "title": "Somewhere towards the end",
                "author_name": ["Diana Athill"],
                "first_publish_year": 2008,
                "language": ["eng"],
            }
        ]
    }
)


class FakeGetter:
    def __init__(self, pages: dict[str, str] | None = None) -> None:
        self.pages = pages or {OL_PREFIX: OL_NO_DOCS}
        self.requests: list[str] = []

    def get(self, url: str, *, timeout: float | None = None) -> str | None:
        self.requests.append(url)
        return next((body for prefix, body in self.pages.items() if url.startswith(prefix)), None)


class FakeProposer:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.calls: list[list[dict[str, Any]]] = []

    def propose(self, items: Any, *, timeout: float) -> Any:
        self.calls.append([dict(item) for item in items])
        return copy.deepcopy(self.answer)


def _nonfiction_record(**extra: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "identity_key": AUTODAFES_KEY,
        "candidate_id": AUTODAFES_ID,
        "title": AUTODAFES_TITLE,
        "primary_authors": list(AUTODAFES_AUTHORS),
        "publisher": "Éditions de l'Aube",
        "publication_year": 2026,
        "first_seen_date": "2026-11-20",
        "source_evidence": [
            {
                "source_name": "Nonfiction.fr Critiques",
                "source_url": "https://www.nonfiction.fr/",
                "evidence_url": NONFICTION_URL,
                "language": "fr",
            }
        ],
    }
    record.update(extra)
    return record


def _athill_record(**extra: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "identity_key": ATHILL_KEY,
        "candidate_id": ATHILL_ID,
        "title": ATHILL_TITLE,
        "primary_authors": ["Diana Athill"],
        "publisher": "Trampa Ediciones",
        "publication_year": 2024,
        "source_evidence": [{"source_name": "Trampa", "language": "es"}],
    }
    record.update(extra)
    return record


def _workspace(tmp_path: Path, history: list[dict[str, Any]]) -> tuple[Path, Path]:
    state_dir = tmp_path / "state"
    output_dir = tmp_path / "run"
    state_dir.mkdir(exist_ok=True)
    output_dir.mkdir(exist_ok=True)
    keys = [record["identity_key"] for record in history]
    seed_state(state_dir, candidate_history=history)
    seed_state(state_dir, latest_scouting_candidates=[{"identity_key": key} for key in keys])
    (output_dir / "scouting-candidates.json").write_text(
        json.dumps([{"identity_key": key} for key in keys]), encoding="utf-8"
    )
    return state_dir, output_dir


def _run(state_dir: Path, output_dir: Path, proposer: Any, *, today: str = TODAY, getter: Any = None) -> dict:
    return run_original_edition_completion(
        output_dir,
        state_dir,
        effective_date=today,
        scope="undecided",
        getter=getter or FakeGetter(),
        proposer=proposer,
    )


def _history(state_dir: Path) -> list[dict[str, Any]]:
    return read_state(state_dir, "candidate_history")


def _by_key(state_dir: Path) -> dict[str, dict[str, Any]]:
    return {record["identity_key"]: record for record in _history(state_dir)}


def _bytes(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _rendering(candidate_id: str = AUTODAFES_ID, rendering: Any = AUTODAFES_RENDERING) -> dict[str, Any]:
    return {candidate_id: {"english_title": rendering}}


def _title_cell(html: str) -> str:
    start = html.index('<span class="title-cell">')
    return html[start : html.index('<span class="author c-author">', start)]


def _settled_not_found(record: dict[str, Any], looked_up: str) -> dict[str, Any]:
    edition = build_original_edition(credit_url="", confirmation=confirm_original({}, record, []))
    return {**record, "original_edition": edition, "original_edition_lookup_date": looked_up}


def _confirmed_german_original() -> dict[str, Any]:
    edition = {
        "is_translation": "yes",
        "translation_evidence_url": "https://openlibrary.org/works/OL7W",
        "status": STATUS_CONFIRMED,
        "original_title": "Bücherverbrennungen",
        "original_language": "de",
        "language_confirmed": True,
        "original_first_published_year": 2024,
        "confirmation_url": "https://openlibrary.org/works/OL7W",
    }
    assert validate_original_edition(edition)
    return edition


# ── Criterion 1: a Nonfiction.fr book gets a rendering the review shows ──


def test_a_nonfiction_fr_book_gets_a_generated_rendering_shown_in_the_first_row(tmp_path):
    state_dir, output_dir = _workspace(tmp_path, [_nonfiction_record()])
    proposer = FakeProposer(_rendering())

    result = _run(state_dir, output_dir, proposer)

    assert result["english_title_rendered"] == 1
    assert len(proposer.calls) == 1
    assert proposer.calls[0][0]["needs_english_title"] is True
    assert "original_settled" not in proposer.calls[0][0]
    record = _history(state_dir)[0]
    assert record["english_title"] == AUTODAFES_RENDERING
    assert record["english_title_type"] == TITLE_TYPE_GENERATED_RENDERING
    assert record["english_title_provenance"] == {
        "kind": TITLE_TYPE_GENERATED_RENDERING,
        "research_sources": [],
        "mapping": {"original_title": AUTODAFES_TITLE, "original_authors": AUTODAFES_AUTHORS},
    }
    assert effective_title_kind(record) == TITLE_TYPE_GENERATED_RENDERING
    assert record[ENGLISH_TITLE_LOOKUP_DATE_FIELD] == TODAY
    # Criterion 6: the authoritative title and authors never change.
    assert record["title"] == AUTODAFES_TITLE
    assert record["primary_authors"] == AUTODAFES_AUTHORS
    # The original edition was still looked up as before.
    assert record["original_edition"]["status"] == STATUS_NOT_FOUND
    assert format_editor_english_title(record) == f"{AUTODAFES_RENDERING} (machine translation)"

    current = json.loads((output_dir / "scouting-candidates.json").read_text(encoding="utf-8"))[0]
    assert current["english_title"] == AUTODAFES_RENDERING
    assert current["english_title_type"] == TITLE_TYPE_GENERATED_RENDERING
    assert read_state(state_dir, "latest_scouting_candidates")[0]["english_title"] == AUTODAFES_RENDERING

    csv_row = {"Title": "", "Author": "", "Update delta": "new", "Signal count": "1", "Source": "Nonfiction.fr"}
    html = build_html_review([_render_neutral_row({**record, **current}, csv_row)], {})
    assert _title_cell(html) == (
        '<span class="title-cell"><span class="title">Autodafés. Ces livres qu’on brûle</span>'
        f'<span class="sub" title="machine translation">{AUTODAFES_RENDERING}</span></span>'
    )


@pytest.mark.usefixtures("pin_on_codex_cli")
def test_the_codex_proposer_returns_the_rendering_through_the_response_schema(tmp_path):
    class Runner:
        def __init__(self) -> None:
            self.items: list[dict[str, Any]] = []

        def __call__(self, command: list[str], **kwargs: Any) -> Any:
            isolated = Path(command[command.index("-C") + 1])
            self.items = json.loads((isolated / "items.json").read_text(encoding="utf-8"))
            assert json.loads((isolated / "response-schema.json").read_text(encoding="utf-8")) == (
                PROPOSAL_RESPONSE_SCHEMA
            )
            answer = {
                "proposals": [
                    {
                        "candidate_id": AUTODAFES_ID,
                        "original_title": None,
                        "original_language": None,
                        "english_title": AUTODAFES_RENDERING,
                    }
                ]
            }
            response = Path(command[command.index("--output-last-message") + 1])
            response.write_text(json.dumps(answer), encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    runner = Runner()
    state_dir, output_dir = _workspace(tmp_path, [_nonfiction_record()])
    proposer = CodexOriginalTitleProposer(runner=runner, model="", reasoning_effort="")

    _run(state_dir, output_dir, proposer)

    assert runner.items[0]["needs_english_title"] is True
    assert _history(state_dir)[0]["english_title"] == AUTODAFES_RENDERING
    assert proposer.propose(runner.items, timeout=PROPOSAL_CALL_TIMEOUT_SECONDS) == {
        AUTODAFES_ID: {"english_title": AUTODAFES_RENDERING}
    }


# ── Criterion 2: an existing English title is never changed ──────────────


SOURCED_TITLE = {
    "english_title": "Somewhere Towards the End",
    "english_title_type": TITLE_TYPE_SOURCED_PUBLISHED,
    "english_title_provenance": {
        "kind": TITLE_TYPE_SOURCED_PUBLISHED,
        "research_sources": ["https://openlibrary.org/works/OL1W"],
        "mapping": {
            "original_title": ATHILL_TITLE,
            "original_authors": ["Diana Athill"],
            "published_title": "Somewhere Towards the End",
            "published_authors": ["Diana Athill"],
        },
    },
}


def _titled_records() -> list[dict[str, Any]]:
    helper = _nonfiction_record(
        english_title="Autos-da-fé",
        english_title_type=TITLE_TYPE_GENERATED_RENDERING,
        english_title_provenance={"kind": TITLE_TYPE_GENERATED_RENDERING, "research_sources": []},
    )
    sourced = _athill_record(**copy.deepcopy(SOURCED_TITLE))
    assert is_valid_sourced_published_title(sourced)
    # An editor's own wording, untyped, as a corrected value is stored.
    corrected = _nonfiction_record(
        identity_key="la fabrique du consentement|anne martin",
        candidate_id="candidate-0002",
        title="La fabrique du consentement",
        primary_authors=["Anne Martin"],
        english_title="Manufacturing Consent, as the editor wrote it",
    )
    return [helper, sourced, corrected]


def test_a_record_with_an_english_title_keeps_it_byte_for_byte_while_its_original_is_looked_up(tmp_path):
    records = _titled_records()
    state_dir, output_dir = _workspace(tmp_path, records)
    answer = {
        record["candidate_id"]: {"original_title": None, "original_language": None, "english_title": "Other"}
        for record in records
    }
    proposer = FakeProposer(answer)

    result = _run(state_dir, output_dir, proposer)

    assert result["english_title_rendered"] == result["english_title_not_rendered"] == 0
    assert all("needs_english_title" not in item for item in proposer.calls[0])
    fresh = _by_key(state_dir)
    for before in records:
        after = fresh[before["identity_key"]]
        assert ENGLISH_TITLE_LOOKUP_DATE_FIELD not in after
        for field_name in ("title", "primary_authors", "english_title", "english_title_type"):
            assert _bytes(after.get(field_name)) == _bytes(before.get(field_name))
        assert _bytes(after.get("english_title_provenance")) == _bytes(before.get("english_title_provenance"))


def test_a_settled_record_with_an_english_title_is_never_asked_and_stays_byte_identical(tmp_path):
    records = [_settled_not_found(record, TODAY) for record in _titled_records()]
    state_dir, output_dir = _workspace(tmp_path, records)
    proposer = FakeProposer({})

    _run(state_dir, output_dir, proposer)

    assert proposer.calls == []
    assert _bytes(_by_key(state_dir)) == _bytes({record["identity_key"]: record for record in records})


# ── Criterion 3: a confirmed English original wins over the rendering ────


def test_a_confirmed_english_original_wins_over_a_rendering_from_the_same_answer(tmp_path):
    state_dir, output_dir = _workspace(tmp_path, [_athill_record()])
    answer = {
        ATHILL_ID: {
            "original_title": "Somewhere Towards the End",
            "original_language": "en",
            "english_title": "Now That the End Draws Near",
        }
    }
    proposer = FakeProposer(answer)

    result = _run(state_dir, output_dir, proposer, getter=FakeGetter({OL_PREFIX: OL_ENGLISH_DOCS}))

    assert proposer.calls[0][0]["needs_english_title"] is True
    assert result["confirmed"] == result["english_title_applied"] == 1
    record = _history(state_dir)[0]
    assert record["original_edition"]["status"] == STATUS_CONFIRMED
    assert record["english_title"] == "Somewhere towards the end"
    assert record["english_title_type"] == TITLE_TYPE_SOURCED_PUBLISHED
    assert is_valid_sourced_published_title(record)
    current = json.loads((output_dir / "scouting-candidates.json").read_text(encoding="utf-8"))[0]
    assert current["english_title_type"] == TITLE_TYPE_SOURCED_PUBLISHED
    assert record["title"] == ATHILL_TITLE and record["primary_authors"] == ["Diana Athill"]


# ── Criterion 4: a settled record is asked once; its original stays ──────


@pytest.mark.parametrize("settled", ["confirmed", "recently_not_found"])
def test_a_settled_record_without_an_english_title_is_asked_once_and_keeps_its_original(tmp_path, settled):
    if settled == "confirmed":
        record = _nonfiction_record(
            original_edition=_confirmed_german_original(), original_edition_lookup_date="2026-09-01"
        )
    else:
        record = _settled_not_found(_nonfiction_record(), "2026-11-20")
    original_before = _bytes(record["original_edition"])
    state_dir, output_dir = _workspace(tmp_path, [record])
    # Whatever the model says about the original is not used.
    answer = {
        AUTODAFES_ID: {
            "original_title": "Somewhere Else Entirely",
            "original_language": "en",
            "english_title": AUTODAFES_RENDERING,
        }
    }
    proposer = FakeProposer(answer)
    getter = FakeGetter({OL_PREFIX: OL_ENGLISH_DOCS})

    first = _run(state_dir, output_dir, proposer, getter=getter)
    second = _run(state_dir, output_dir, proposer, getter=getter)

    assert len(proposer.calls) == 1
    assert proposer.calls[0][0]["needs_english_title"] is True
    assert proposer.calls[0][0]["original_settled"] is True
    assert getter.requests == []
    assert first["skipped_recent"] == 1 and first["english_title_rendered"] == 1
    assert first["confirmed"] == first["not_found"] == 0
    assert second["english_title_rendered"] == 0
    after = _history(state_dir)[0]
    assert _bytes(after["original_edition"]) == original_before
    assert after["original_edition_lookup_date"] == record["original_edition_lookup_date"]
    assert after["english_title"] == AUTODAFES_RENDERING
    assert after["english_title_type"] == TITLE_TYPE_GENERATED_RENDERING
    assert after["title"] == AUTODAFES_TITLE and after["primary_authors"] == AUTODAFES_AUTHORS
    current = json.loads((output_dir / "scouting-candidates.json").read_text(encoding="utf-8"))[0]
    assert current["english_title"] == AUTODAFES_RENDERING
    assert current[ENGLISH_TITLE_LOOKUP_DATE_FIELD] == TODAY


# ── Criterion 5: no rendering rests RETRY_AFTER_DAYS ─────────────────────


@pytest.mark.parametrize(
    "answer",
    [
        {},
        _rendering(rendering=None),
        _rendering(rendering="   "),
        _rendering(rendering=AUTODAFES_TITLE),
        _rendering(rendering="AUTODAFÉS. Ces livres qu’on brûle"),
        _rendering(rendering=17),
    ],
    ids=["absent", "null", "blank", "the-title", "the-title-normalized", "not-a-string"],
)
def test_no_rendering_leaves_no_english_title_and_rests_until_the_retry(tmp_path, answer):
    record = _settled_not_found(_nonfiction_record(), TODAY)
    state_dir, output_dir = _workspace(tmp_path, [record])
    proposer = FakeProposer(answer)

    result = _run(state_dir, output_dir, proposer)
    after = _history(state_dir)[0]
    assert result["english_title_not_rendered"] == 1
    assert not after.get("english_title")
    assert "english_title_type" not in after and "english_title_provenance" not in after
    assert after[ENGLISH_TITLE_LOOKUP_DATE_FIELD] == TODAY
    assert _bytes(after["original_edition"]) == _bytes(record["original_edition"])

    almost = (date.fromisoformat(TODAY) + timedelta(days=RETRY_AFTER_DAYS - 1)).isoformat()
    _run(state_dir, output_dir, proposer, today=almost)
    assert len(proposer.calls) == 1

    due = (date.fromisoformat(TODAY) + timedelta(days=RETRY_AFTER_DAYS)).isoformat()
    _run(state_dir, output_dir, proposer, today=due)
    assert len(proposer.calls) == 2
    assert proposer.calls[1][0]["needs_english_title"] is True


def test_a_failed_proposal_call_dates_nothing_so_the_next_run_asks_again(tmp_path):
    record = _settled_not_found(_nonfiction_record(), TODAY)
    state_dir, output_dir = _workspace(tmp_path, [record])

    result = _run(state_dir, output_dir, FakeProposer(None))

    assert result["proposal_unavailable"] == 1
    assert _bytes(_history(state_dir)) == _bytes([record])


# ── Only non-English books need a rendering ──────────────────────────────


def test_an_english_list_book_is_never_asked_for_a_rendering():
    english = _nonfiction_record(
        source_evidence=[{"source_name": "NPR", "language": "en"}],
        original_edition=_confirmed_german_original(),
    )
    proposer = FakeProposer({})

    report = complete_originals([english], getter=FakeGetter(), proposer=proposer, today=date.fromisoformat(TODAY))

    assert proposer.calls == []
    assert report.skipped_recent == 1


# ── The merge into fresh history and the snapshot projection ─────────────


def test_the_merge_never_overwrites_an_english_title_written_meanwhile_nor_the_original():
    source = _settled_not_found(_nonfiction_record(), "2026-11-20")
    source.update(
        english_title=AUTODAFES_RENDERING,
        english_title_type=TITLE_TYPE_GENERATED_RENDERING,
        english_title_provenance={"kind": TITLE_TYPE_GENERATED_RENDERING, "research_sources": []},
        english_title_lookup_date=TODAY,
    )
    fresh = _settled_not_found(_nonfiction_record(), "2026-11-21")
    fresh["english_title"] = "Written by another writer"
    before = _bytes(fresh)

    _merge_into_fresh(fresh, source, originals_looked_up=set(), renderings_asked={AUTODAFES_KEY})

    assert _bytes(fresh) == before


def test_the_merge_fills_a_rendering_into_a_record_still_without_an_english_title():
    source = _nonfiction_record(
        english_title=AUTODAFES_RENDERING,
        english_title_type=TITLE_TYPE_GENERATED_RENDERING,
        english_title_provenance={"kind": TITLE_TYPE_GENERATED_RENDERING, "research_sources": []},
        english_title_lookup_date=TODAY,
    )
    fresh = _nonfiction_record(original_edition=_confirmed_german_original())
    original_before = _bytes(fresh["original_edition"])

    _merge_into_fresh(fresh, source, originals_looked_up=set(), renderings_asked={AUTODAFES_KEY})

    assert fresh["english_title"] == AUTODAFES_RENDERING
    assert fresh[ENGLISH_TITLE_LOOKUP_DATE_FIELD] == TODAY
    assert _bytes(fresh["original_edition"]) == original_before


def test_the_rendering_lookup_date_is_a_learned_field_copied_to_snapshot_rows():
    assert ENGLISH_TITLE_LOOKUP_DATE_FIELD in LEARNED_FIELDS
    history = [_nonfiction_record(english_title_lookup_date=TODAY)]
    titled_row = {"identity_key": AUTODAFES_KEY, "english_title": "Kept"}

    rows, copied = project_original_editions(history, [{"identity_key": AUTODAFES_KEY}, titled_row])

    assert copied == 2
    assert rows[0][ENGLISH_TITLE_LOOKUP_DATE_FIELD] == TODAY
    assert rows[1]["english_title"] == "Kept"


# ── The response contract ────────────────────────────────────────────────


def test_the_response_keeps_a_rendering_with_or_without_an_original():
    payload = {
        "proposals": [
            {"candidate_id": "a", "original_title": None, "original_language": None, "english_title": " Burnt "},
            {
                "candidate_id": "b",
                "original_title": "We Are as Gods",
                "original_language": "en",
                "english_title": "We Are Like Gods",
            },
            {"candidate_id": "c", "original_title": None, "original_language": None, "english_title": None},
            {"candidate_id": "d", "original_title": None, "original_language": None, "english_title": "x" * 301},
            {"candidate_id": "e", "original_title": "Old Shape", "original_language": "en"},
        ]
    }

    assert validate_proposal_response(payload, {"a", "b", "c", "d", "e"}) == {
        "a": {"english_title": "Burnt"},
        "b": {"original_title": "We Are as Gods", "original_language": "en", "english_title": "We Are Like Gods"},
        "e": {"original_title": "Old Shape", "original_language": "en"},
    }


def test_a_non_string_rendering_is_a_malformed_response():
    payload = {
        "proposals": [{"candidate_id": "a", "original_title": None, "original_language": None, "english_title": 1}]
    }

    assert validate_proposal_response(payload, {"a"}) is None

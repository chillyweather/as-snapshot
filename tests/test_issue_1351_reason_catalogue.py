"""The Reason Catalogue command (issue #1351), run in process against a fake model.

The fake stands where ``model_client_for(pin)`` returns the real client: it
reads each request's input files, records every request, and answers from
recorded answers keyed by note text. Every note, title and author here is
invented; no test reads data/decision-corpus/ or calls a real model.
"""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from autoscout import reason_catalogue
from autoscout.__main__ import main
from autoscout.codex_model_pin import load_reason_catalogue_model_pin
from autoscout.codex_model_pin import load_stage_model_pins
from autoscout.model_client import ModelCallResult
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelFailure
from autoscout.model_client import claude_output_schema
from autoscout.ranking_benchmark import HELD_OUT_FROM
from tests.state_store_support import seed_state
from tests.state_store_support import state_snapshot

REPO_ROOT = Path(__file__).resolve().parents[1]

NOTE_TWO_REASONS = "Слишком американская история, да ещё и сборник рецептов для кухни."
NOTE_BAD_SPAN = "Книга о шахматных турнирах прошлого века, читателю это сейчас неинтересно."
NOTE_INTEREST = "Хорошая популярная наука, такое у нас хорошо продаётся."
NOTE_ROW_REFERENCE = "Смотри строку номер четырнадцать выше, то же самое."
NOTE_NO_REASON = "Любопытно, но пока непонятно, что с ней делать дальше."
NOTE_HELD_OUT = "Опять американская книга про успех, нам такое не подходит."
NOTE_BARE = "Нет."

# Recorded answers of the fake model, by note text.
ANSWERS: dict[str, dict[str, Any]] = {
    NOTE_TWO_REASONS: {
        "verdict": "reasons",
        "reasons": [
            {"id": "too-american", "span": "Слишком американская история"},
            {"id": "format", "span": "сборник рецептов"},
        ],
    },
    NOTE_BAD_SPAN: {
        "verdict": "reasons",
        "reasons": [{"id": "market-taste", "span": "читателю это сейчас неинтересно"}],
    },
    NOTE_INTEREST: {"verdict": "reasons", "reasons": [{"id": "popular-science", "span": "популярная наука"}]},
    NOTE_ROW_REFERENCE: {"verdict": "unreadable", "reasons": []},
    NOTE_NO_REASON: {"verdict": "no_reason", "reasons": []},
    NOTE_HELD_OUT: {"verdict": "reasons", "reasons": [{"id": "too-american", "span": "американская книга"}]},
}

CATALOGUE_REASONS = [
    {
        "id": "too-american",
        "group": "rejection",
        "name_en": "Too American",
        "name_ru": "Слишком американская",
        "definition": "The note says the book speaks to an American reader only.",
    },
    {
        "id": "format",
        "group": "rejection",
        "name_en": "Format",
        "name_ru": "Формат",
        "definition": "The note names a format the house does not publish, such as cookbooks.",
    },
    {
        "id": "market-taste",
        "group": "rejection",
        "name_en": "Market taste",
        "name_ru": "Вкус рынка",
        "definition": "The note says the topic does not sell to Russian readers.",
    },
    {
        "id": "popular-science",
        "group": "interest",
        "name_en": "Popular science",
        "name_ru": "Научпоп",
        "definition": "The note welcomes popular science that sells.",
    },
]

DRAFT_ANSWER = {
    "reasons": [
        {
            "id": "too-american",
            "group": "rejection",
            "name_en": "Too American",
            "name_ru": "Слишком американская",
            "definition": "The note says the book speaks to an American reader only.",
        },
        {
            "id": "quoted",
            "group": "interest",
            "name_en": "Quoted",
            "name_ru": "Цитата",
            "definition": f"Like {NOTE_INTEREST}",
        },
    ]
}

PROFILE_MARKER = "hard-rule-subject-zz"


def _record(index: int, status: str, note: str, date: str | None, note_type: str = "unknown") -> dict[str, Any]:
    return {
        "candidate_id": f"candidate-{index:024x}",
        "identity_key": f"invented title {index}|invented author {index}",
        "title": f"Invented Title {index}",
        "authors": [f"Invented Author {index}"],
        "editor_status": status,
        "editor_note": note,
        "decision_date": date,
        "note_type": note_type,
        "feedback_dimensions": {"editorial_appeal": "unspecified"},
        "seen": {"description": f"Invented description {index}"},
        "editor_decisions": [{"status": status, "note": note, "decision_date": date}],
    }


RECORDS = [
    _record(1, "reject", NOTE_TWO_REASONS, "2026-09-01"),
    _record(2, "reject", NOTE_BAD_SPAN, "2026-11-10"),
    _record(3, "interested", NOTE_INTEREST, "2026-10-05"),
    _record(4, "reject", NOTE_ROW_REFERENCE, None),
    _record(5, "maybe_watch", NOTE_NO_REASON, "2026-10-20"),
    _record(6, "reject", NOTE_HELD_OUT, HELD_OUT_FROM),
    _record(7, "reject", NOTE_BARE, "2026-09-02", "bare_refusal"),
    _record(8, "reject", "", "2026-09-03", "no_note"),
    _record(9, "reject", "   ", "2026-09-04", "no_note"),
    _record(10, "reject", NOTE_TWO_REASONS, "2026-11-20"),
]
TAKEN = 7


class FakeModel:
    """Answers from ANSWERS; notes listed in ``failing`` make their whole call fail."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.failing: set[str] = set()
        self.draft_answer: Any = DRAFT_ANSWER
        self.answers = dict(ANSWERS)
        # A sorting answer to give instead of the recorded ones, and notes to leave out of an answer.
        self.sort_payload: Any = None
        self.omitted: set[str] = set()
        # A second answer to give for the same item number, by note text.
        self.repeated: dict[str, dict[str, Any]] = {}

    def run(self, request: Any, *, timeout: float, runner: Any = None) -> ModelCallResult:
        files = {name: (request.working_dir / name).read_text(encoding="utf-8") for name in request.input_files}
        self.requests.append(
            {"prompt": request.prompt, "files": files, "purpose": request.purpose, "web_search": request.web_search}
        )
        if request.purpose == reason_catalogue.PURPOSE_DRAFT:
            return ModelCallResult(ModelCallStatus.ANSWERED, payload=self.draft_answer)
        items = json.loads(files["notes.json"])["items"]
        if any(item["note"] in self.failing for item in items):
            return ModelCallResult(ModelCallStatus.EXIT_NONZERO, 503, failure=ModelFailure.SERVICE_ERROR)
        if self.sort_payload is not None:
            return ModelCallResult(ModelCallStatus.ANSWERED, payload=self.sort_payload)
        answered = [item for item in items if item["note"] not in self.omitted]
        payload = [{"item": item["item"], **self.answers[item["note"]]} for item in answered]
        payload += [
            {"item": item["item"], **self.repeated[item["note"]]} for item in answered if item["note"] in self.repeated
        ]
        return ModelCallResult(ModelCallStatus.ANSWERED, payload={"items": payload})

    def sorted_notes(self) -> list[str]:
        return [
            item["note"]
            for request in self.requests
            if request["purpose"] != reason_catalogue.PURPOSE_DRAFT
            for item in json.loads(request["files"]["notes.json"])["items"]
        ]


class Setup:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.corpus = tmp_path / "data" / "decision-corpus" / "2026-12-01-0123456789ab"
        self.catalogue = tmp_path / "configs" / "reason-catalogue.json"
        self.pin_file = tmp_path / "pin.json"
        self.model = FakeModel()
        self.write_corpus(RECORDS)
        self.write_catalogue(CATALOGUE_REASONS)
        self.write_pin("opencode-go")
        monkeypatch.setattr(reason_catalogue, "PIN_PATH", self.pin_file)
        monkeypatch.setattr(reason_catalogue, "model_client_for", lambda pin: self.model)

    def write_corpus(self, records: list[dict[str, Any]]) -> None:
        self.corpus.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
        (self.corpus / "decisions.jsonl").write_text(text, encoding="utf-8")
        manifest = {
            "source_commit": "0123456789abcdef",
            "records_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "exported_at": "2026-12-01T10:00:00+00:00",
        }
        (self.corpus / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def write_catalogue(self, reasons: list[dict[str, Any]], **extra: Any) -> None:
        self.catalogue.parent.mkdir(parents=True, exist_ok=True)
        document = {"format_version": 1, "reasons": reasons, **extra}
        self.catalogue.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")

    def write_pin(self, backend: str) -> None:
        entry = {"model": "invented-model", "reasoning_effort": "high", "backend": backend}
        self.pin_file.write_text(json.dumps({"reason_catalogue": entry}), encoding="utf-8")

    def sort(self, *extra: str) -> int:
        return main(
            ["reason-catalogue", "sort", "--corpus-dir", str(self.corpus), "--catalogue", str(self.catalogue), *extra]
        )

    def draft(self) -> int:
        return main(["reason-catalogue", "draft", "--corpus-dir", str(self.corpus), "--catalogue", str(self.catalogue)])

    def report(self, *extra: str) -> int:
        return main(["reason-catalogue", "report", "--corpus-dir", str(self.corpus), *extra])

    def labels(self) -> dict[str, dict[str, Any]]:
        path = self.corpus / "reason-catalogue" / "note-labels.jsonl"
        lines = path.read_text(encoding="utf-8").split("\n")
        records = [json.loads(line) for line in lines if line]
        return {record["candidate_id"]: record for record in records}

    def report_json(self) -> dict[str, Any]:
        return json.loads((self.corpus / "reason-catalogue" / "report.json").read_text(encoding="utf-8"))

    def run_info(self) -> dict[str, Any]:
        return json.loads((self.corpus / "reason-catalogue" / "run.json").read_text(encoding="utf-8"))


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    return Setup(tmp_path, monkeypatch)


def _id(index: int) -> str:
    return f"candidate-{index:024x}"


def _reasons(entry: dict[str, Any]) -> dict[str, str]:
    return {reason["id"]: reason["span"] for reason in entry["reasons"]}


def _entry(report: dict[str, Any], reason_id: str) -> dict[str, Any]:
    return next(entry for group in report["groups"].values() for entry in group if entry["id"] == reason_id)


def test_every_note_with_text_gets_one_outcome_and_a_compound_note_counts_under_both(setup: Setup) -> None:
    assert setup.sort() == 0
    labels = setup.labels()
    assert set(labels) == {_id(index) for index in (1, 2, 3, 4, 5, 6, 10)}
    assert _reasons(labels[_id(1)]) == {"too-american": "Слишком американская история", "format": "сборник рецептов"}
    assert labels[_id(3)]["outcome"] == "reasons"
    assert labels[_id(4)]["outcome"] == "unclear"
    assert labels[_id(5)]["outcome"] == "no_reason"
    report = setup.report_json()
    assert _entry(report, "too-american")["total"] == 3
    assert _entry(report, "format")["total"] == 2
    assert [entry["id"] for entry in report["groups"]["interest"]] == ["popular-science"]
    assert _entry(report, "popular-science")["by_status"]["interested"] == 1


def test_labels_are_keyed_by_candidate_id_and_decision_date_and_carry_the_period(setup: Setup) -> None:
    assert setup.sort() == 0
    labels = setup.labels()
    assert (labels[_id(1)]["decision_date"], labels[_id(1)]["period"]) == ("2026-09-01", "development")
    assert (labels[_id(6)]["decision_date"], labels[_id(6)]["period"]) == (HELD_OUT_FROM, "held_out")
    assert (labels[_id(4)]["decision_date"], labels[_id(4)]["period"]) == (None, "undated")


# Issue #1382 changed the rule these two tests pin: a note whose every reason
# code drops is a failure that is tried again, no longer a final "unclear".
def test_a_note_whose_only_reason_has_a_span_not_in_the_note_is_a_failure(setup: Setup) -> None:
    setup.model.answers[NOTE_BAD_SPAN] = {
        "verdict": "reasons",
        "reasons": [{"id": "market-taste", "span": "шахматная тема"}],
    }
    assert setup.sort() == 3
    label = setup.labels()[_id(2)]
    assert label["outcome"] == "failure"
    assert label["cause"] == "span_not_in_note"
    assert label["reasons"] == []
    assert _entry(setup.report_json(), "market-taste")["total"] == 0


def test_a_note_whose_only_reason_id_is_outside_the_catalogue_is_a_failure_with_its_cause(setup: Setup) -> None:
    setup.model.answers[NOTE_INTEREST] = {
        "verdict": "reasons",
        "reasons": [{"id": "invented", "span": "популярная наука"}],
    }
    assert setup.sort() == 3
    label = setup.labels()[_id(3)]
    assert (label["outcome"], label["cause"]) == ("failure", "unknown_reason")


def test_bare_refusals_and_empty_notes_are_never_sent_labelled_or_counted(setup: Setup) -> None:
    assert setup.sort() == 0
    labels = setup.labels()
    assert not {_id(7), _id(8), _id(9)} & set(labels)
    assert all(NOTE_BARE not in json.dumps(request, ensure_ascii=False) for request in setup.model.requests)
    report = setup.report_json()
    assert report["not_labelled"] == 3
    assert report["outcomes"]["total"] == TAKEN
    counted = sum(entry["total"] for group in report["groups"].values() for entry in group)
    assert counted == 7  # notes 1 and 10 under two reasons each, 2, 3 and 6 under one


def test_a_failed_call_records_failures_exits_3_and_the_next_run_retries_only_those(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 2)
    setup.model.failing = {NOTE_INTEREST}
    assert setup.sort() == 3
    labels = setup.labels()
    failed = {candidate for candidate, label in labels.items() if label["outcome"] == "failure"}
    assert _id(3) in failed
    assert all(labels[candidate]["cause"] == "service_error" for candidate in failed)
    failed_notes = {labels[candidate]["note"] for candidate in failed}
    setup.model.failing = set()
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert set(setup.model.sorted_notes()) == failed_notes
    assert all(label["outcome"] != "failure" for label in setup.labels().values())


def test_a_second_run_with_nothing_changed_makes_no_model_call(setup: Setup) -> None:
    assert setup.sort() == 0
    first = setup.labels()
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert setup.model.requests == []
    assert setup.labels() == first
    assert setup.run_info()["cache"]["reused"] == 6


def test_a_changed_note_is_the_only_one_labelled_again(setup: Setup) -> None:
    assert setup.sort() == 0
    changed = "Это кулинарная книга, а формат рецептов мы не издаём."
    setup.model.answers[changed] = {"verdict": "reasons", "reasons": [{"id": "format", "span": "формат рецептов"}]}
    records = [dict(record) for record in RECORDS]
    records[4] = {**records[4], "editor_note": changed}
    setup.write_corpus(records)
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert setup.model.sorted_notes() == [changed]
    assert _reasons(setup.labels()[_id(5)]) == {"format": "формат рецептов"}


def test_a_changed_catalogue_labels_every_note_again_but_order_and_extra_keys_do_not(setup: Setup) -> None:
    assert setup.sort() == 0
    setup.write_catalogue(list(reversed(CATALOGUE_REASONS)), draft={"notes_read": 3})
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert setup.model.requests == []
    changed = [dict(reason) for reason in CATALOGUE_REASONS]
    changed[0]["definition"] = "The note says the book is written for Americans."
    setup.write_catalogue(changed)
    assert setup.sort() == 0
    assert len(setup.model.sorted_notes()) == 6


def test_a_changed_prompt_labels_every_note_again(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    assert setup.sort() == 0
    monkeypatch.setattr(reason_catalogue, "SORT_PROMPT", reason_catalogue.SORT_PROMPT + "\nBe careful.")
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert len(setup.model.sorted_notes()) == 6


def test_the_draft_sees_only_development_notes_and_writes_a_new_proposal(setup: Setup) -> None:
    assert setup.draft() == 0
    (request,) = setup.model.requests
    sent = json.loads(request["files"]["notes.json"])["notes"]
    assert {item["note"] for item in sent} == {NOTE_TWO_REASONS, NOTE_INTEREST, NOTE_NO_REASON}
    assert all(set(item) == {"editor_status", "note"} for item in sent)
    draft = json.loads((setup.catalogue.parent / "reason-catalogue.draft.json").read_text(encoding="utf-8"))
    # The proposed reason that quotes a note verbatim is dropped.
    assert [reason["id"] for reason in draft["reasons"]] == ["too-american"]
    assert draft["draft"]["notes_read"] == 3
    assert NOTE_INTEREST not in json.dumps(draft, ensure_ascii=False)


def test_the_draft_never_overwrites_a_draft(setup: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    assert setup.draft() == 0
    draft_path = setup.catalogue.parent / "reason-catalogue.draft.json"
    before = draft_path.read_bytes()
    catalogue_before = setup.catalogue.read_bytes()
    setup.model.requests.clear()
    capsys.readouterr()
    assert setup.draft() == 2
    assert "reason_code=draft_exists" in capsys.readouterr().out
    assert setup.model.requests == []
    assert draft_path.read_bytes() == before
    assert setup.catalogue.read_bytes() == catalogue_before


@pytest.mark.parametrize(
    "answer",
    [
        {"reasons": [{"id": "Not Kebab", "group": "other"}]},
        {"reasons": []},
        {"reasons": "too-american"},
        {"items": []},
    ],
)
def test_an_answer_with_no_usable_reason_exits_3_and_writes_nothing(setup: Setup, answer: Any) -> None:
    setup.model.draft_answer = answer
    assert setup.draft() == 3
    assert not (setup.catalogue.parent / "reason-catalogue.draft.json").exists()


def test_the_draft_drops_malformed_and_repeated_reasons_one_by_one_and_keeps_the_rest(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    first, popular = CATALOGUE_REASONS[0], CATALOGUE_REASONS[3]
    setup.model.draft_answer = {
        "reasons": [
            first,
            {**CATALOGUE_REASONS[1], "id": "Not Kebab"},
            {**CATALOGUE_REASONS[2], "group": "other"},
            {**popular, "name_ru": "  "},
            {**first, "name_en": "Too American again"},
            popular,
        ]
    }
    assert setup.draft() == 0
    out = capsys.readouterr().out
    draft_path = setup.catalogue.parent / "reason-catalogue.draft.json"
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    assert draft["reasons"] == [first, popular]
    dropped = [line for line in out.splitlines() if line.startswith("dropped_reason=")]
    assert [line.split(":")[0] for line in dropped] == [
        "dropped_reason=reasons[1]",
        "dropped_reason=market-taste",
        "dropped_reason=popular-science",
        "dropped_reason=too-american",
    ]
    reason_catalogue.load_catalogue(draft_path, [record["editor_note"] for record in RECORDS])


def test_a_draft_input_above_the_ceiling_is_refused_before_any_call(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(reason_catalogue, "DRAFT_INPUT_MAX_CHARS", 50)
    assert setup.draft() == 2
    assert "reason_code=draft_input_too_large" in capsys.readouterr().out
    assert setup.model.requests == []


def test_an_answer_of_the_wrong_shape_leaves_the_batch_as_failures(setup: Setup) -> None:
    setup.model.sort_payload = {"labels": []}
    assert setup.sort() == 3
    labels = setup.labels()
    assert {(label["outcome"], label["cause"]) for label in labels.values()} == {("failure", "answer_unparseable")}


def test_a_note_missing_from_the_answer_fails_and_the_rest_of_the_batch_keeps_its_labels(setup: Setup) -> None:
    setup.model.omitted = {NOTE_INTEREST}
    assert setup.sort() == 3
    labels = setup.labels()
    assert (labels[_id(3)]["outcome"], labels[_id(3)]["cause"]) == ("failure", "missing_from_answer")
    assert _reasons(labels[_id(1)]) == {"too-american": "Слишком американская история", "format": "сборник рецептов"}
    assert labels[_id(5)]["outcome"] == "no_reason"
    assert sum(1 for label in labels.values() if label["outcome"] == "failure") == 1


def test_the_call_ceiling_exits_4_and_keeps_the_labels_already_made(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 2)
    monkeypatch.setattr(reason_catalogue, "MAX_CALLS_PER_RUN", 2)
    assert setup.sort() == 4
    assert len(setup.model.requests) == 2
    labels = setup.labels()
    made = {label["note"] for label in labels.values() if label["outcome"] != "failure"}
    assert len(made) == 4
    assert {label["cause"] for label in labels.values() if label["outcome"] == "failure"} == {"call_ceiling_reached"}
    setup.model.requests.clear()
    monkeypatch.setattr(reason_catalogue, "MAX_CALLS_PER_RUN", 100)
    assert setup.sort() == 0
    assert not made & set(setup.model.sorted_notes())
    assert len(setup.model.sorted_notes()) == 2


def test_the_model_input_holds_only_note_text_and_status(setup: Setup) -> None:
    assert setup.draft() == 0
    assert setup.sort("--recheck", "3") == 0
    forbidden = [PROFILE_MARKER, "Invented Title", "Invented Author", "invented title", "Invented description"]
    forbidden += [record["candidate_id"] for record in RECORDS]
    forbidden += [record["decision_date"] for record in RECORDS if record["decision_date"]]
    notes = {record["editor_note"] for record in RECORDS}
    assert len(setup.model.requests) == 3
    for request in setup.model.requests:
        assert request["web_search"] is False
        sent = request["prompt"] + "".join(request["files"].values())
        assert not [text for text in forbidden if text in sent]
        if request["purpose"] == reason_catalogue.PURPOSE_DRAFT:
            continue
        assert set(request["files"]) == {"catalogue.json", "notes.json"}
        for item in json.loads(request["files"]["notes.json"])["items"]:
            assert set(item) == {"item", "editor_status", "note"}
            assert item["note"] in notes


def _tracked_tree() -> tuple[str, str]:
    status = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "status", "--porcelain", "--untracked-files=no"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    diff = subprocess.run(["git", "-C", str(REPO_ROOT), "diff", "HEAD", "--binary"], capture_output=True, check=True)
    return status, hashlib.sha256(diff.stdout).hexdigest()


def _tree_bytes(directory: Path) -> dict[str, bytes]:
    return {str(path.relative_to(directory)): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def test_a_full_draft_and_sort_write_nothing_but_the_draft_and_the_output_beside_the_corpus(
    setup: Setup, tmp_path: Path
) -> None:
    state_dir = tmp_path / "runs" / "current-weekly-pilot-russian"
    seed_state(
        state_dir,
        candidate_history=[{"identity_key": "invented|author", "title": "Invented", "primary_authors": ["Author"]}],
        editorial_profile={
            "entries": [
                {
                    "id": "taste-0001",
                    "kind": "hard_rule",
                    "scope": "topic",
                    "subject": PROFILE_MARKER,
                    "verbatim_quote": "quote",
                    "provenance": "conversation",
                    "created_at": "2026-01-01",
                    "created_by": "editor",
                    "status": "active",
                }
            ]
        },
    )
    run_dir = tmp_path / "runs" / "2026-12-01"
    run_dir.mkdir(parents=True)
    (run_dir / "workflow-log.json").write_text("{}", encoding="utf-8")
    state_before, run_before, tracked_before = state_snapshot(state_dir), _tree_bytes(run_dir), _tracked_tree()
    corpus_before = _tree_bytes(setup.corpus)
    assert setup.draft() == 0
    assert setup.sort("--recheck", "2") == 0
    assert setup.report() == 0
    assert state_snapshot(state_dir) == state_before
    assert _tree_bytes(run_dir) == run_before
    assert _tracked_tree() == tracked_before
    after = _tree_bytes(setup.corpus)
    assert {name: data for name, data in after.items() if not name.startswith("reason-catalogue/")} == corpus_before
    written = {path.name for path in setup.catalogue.parent.iterdir()}
    assert written == {"reason-catalogue.json", "reason-catalogue.draft.json"}


def test_the_report_markdown_and_json_agree_and_add_up(setup: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    assert setup.sort() == 0
    capsys.readouterr()
    assert setup.report("--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report == setup.report_json()
    assert setup.report() == 0
    markdown = capsys.readouterr().out
    assert markdown == (setup.corpus / "reason-catalogue" / "report.md").read_text(encoding="utf-8")
    for group in report["groups"].values():
        for entry in group:
            assert sum(entry["by_status"].values()) == entry["total"]
            assert sum(entry["by_period"].values()) == entry["total"]
            assert set(entry["by_period"]) == {"development", "held_out", "undated"}
            for example in entry["examples"]:
                assert example in {record["editor_note"] for record in RECORDS}
                assert example in markdown
            assert entry["definition"] in markdown
            assert f"Total: {entry['total']}" in markdown
    assert _entry(report, "too-american")["examples"] == [NOTE_TWO_REASONS, NOTE_HELD_OUT]
    assert _entry(report, "too-american")["by_period"] == {"development": 1, "held_out": 2, "undated": 0}
    outcomes = report["outcomes"]
    assert outcomes["reasons"] + outcomes["no_reason"] + outcomes["unclear"] + outcomes["failure"] == outcomes["total"]
    assert [item["note"] for item in report["no_reason"]] == [NOTE_NO_REASON]
    assert {item["cause"] for item in report["unclear"]} == {"model_said_unclear"}
    for item in report["unclear"] + report["no_reason"]:
        assert item["note"] in markdown
    assert report["periods"]["held_out_from"] == HELD_OUT_FROM
    assert report["versions"]["catalogue_version"] in markdown
    assert report["versions"]["prompt_version"] in markdown


def test_the_recheck_reports_agreement_and_replaces_no_cached_label(setup: Setup) -> None:
    assert setup.sort() == 0
    first = setup.labels()
    setup.model.answers[NOTE_TWO_REASONS] = {"verdict": "unreadable", "reasons": []}
    setup.model.requests.clear()
    assert setup.sort("--recheck", "6", "--seed", "7") == 0
    recheck = setup.run_info()["recheck"]
    assert (recheck["sampled"], recheck["compared"], recheck["agreed"]) == (6, 6, 5)
    assert {request["purpose"] for request in setup.model.requests} == {reason_catalogue.PURPOSE_RECHECK}
    assert setup.labels() == first
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert setup.model.requests == []


@pytest.mark.parametrize(
    ("prepare", "code"),
    [
        (lambda s: (s.corpus / "manifest.json").unlink(), "no_corpus"),
        (lambda s: s.catalogue.unlink(), "no_catalogue"),
        (lambda s: s.write_catalogue([{**CATALOGUE_REASONS[0], "id": "Bad Id"}]), "catalogue_invalid"),
        (lambda s: s.write_catalogue(CATALOGUE_REASONS * 2), "catalogue_invalid"),
        (
            lambda s: s.write_catalogue([{**CATALOGUE_REASONS[0], "definition": f"For example: {NOTE_BAD_SPAN}"}]),
            "catalogue_invalid",
        ),
        (lambda s: s.write_pin("codex-cli"), "pin_backend_not_allowed"),
        (lambda s: s.pin_file.write_text("{}", encoding="utf-8"), "pin_invalid"),
    ],
)
def test_sort_refusals_exit_2_with_a_reason_code_and_call_no_model(
    setup: Setup, capsys: pytest.CaptureFixture[str], prepare: Any, code: str
) -> None:
    prepare(setup)
    assert setup.sort() == 2
    out = capsys.readouterr().out
    assert f"reason_code={code}" in out
    assert "error=" in out
    assert setup.model.requests == []
    assert not (setup.corpus / "reason-catalogue").exists()


def test_the_draft_refuses_a_pin_on_a_backend_with_tools(setup: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    setup.write_pin("codex-cli")
    assert setup.draft() == 2
    assert "reason_code=pin_backend_not_allowed" in capsys.readouterr().out
    assert setup.model.requests == []


def test_report_needs_labels_and_no_pin(setup: Setup, capsys: pytest.CaptureFixture[str]) -> None:
    assert setup.report() == 2
    assert "reason_code=no_labels" in capsys.readouterr().out
    assert setup.sort() == 0
    setup.pin_file.unlink()
    assert setup.report() == 0


@pytest.mark.parametrize("place", ["configs", "runs/2026-12-01", "docs/not-an-export", "data/decision-corpus"])
def test_a_corpus_inside_the_repository_but_not_under_the_corpus_root_is_refused(
    place: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # The paths need not exist: the location is judged before anything is read.
    assert main(["reason-catalogue", "report", "--corpus-dir", str(REPO_ROOT / place)]) == 2
    assert "reason_code=corpus_dir_not_allowed" in capsys.readouterr().out


@pytest.mark.parametrize("place", ["exports/2026-12-01-0123456789ab", "data/decision-corpus/old/2026-12-01-0123"])
@pytest.mark.parametrize("action", ["sort", "draft", "report"])
def test_no_action_reads_or_writes_a_corpus_where_git_would_not_ignore_its_notes(
    setup: Setup,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
    place: str,
) -> None:
    monkeypatch.setattr(reason_catalogue, "repository_root", lambda: tmp_path)
    assert setup.sort() == 0  # the corpus root itself is accepted
    setup.model.requests.clear()
    setup.corpus = tmp_path / place
    setup.write_corpus(RECORDS)
    (setup.corpus / "reason-catalogue").mkdir()
    (setup.corpus / "reason-catalogue" / "note-labels.jsonl").write_text("", encoding="utf-8")
    (setup.corpus / "reason-catalogue" / "run.json").write_text("{}", encoding="utf-8")
    before = _tree_bytes(tmp_path)
    capsys.readouterr()
    assert getattr(setup, action)() == 2
    assert "reason_code=corpus_dir_not_allowed" in capsys.readouterr().out
    assert setup.model.requests == []
    assert _tree_bytes(tmp_path) == before


def test_a_draft_inside_the_repository_but_outside_configs_is_refused_before_any_call(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(reason_catalogue, "repository_root", lambda: tmp_path)
    setup.catalogue = tmp_path / "docs" / "reasons.json"
    setup.write_catalogue(CATALOGUE_REASONS)
    before = _tree_bytes(tmp_path)
    assert setup.draft() == 2
    assert "reason_code=draft_path_not_allowed" in capsys.readouterr().out
    assert setup.model.requests == []
    assert _tree_bytes(tmp_path) == before


def test_a_draft_directly_under_configs_of_the_repository_is_written(
    setup: Setup, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reason_catalogue, "repository_root", lambda: tmp_path)
    assert setup.catalogue == tmp_path / "configs" / "reason-catalogue.json"
    assert setup.draft() == 0
    assert (tmp_path / "configs" / "reason-catalogue.draft.json").is_file()


@pytest.mark.parametrize(
    "item",
    [
        {"verdict": "reasons"},
        {"verdict": "reasons", "reasons": 5},
        {"verdict": "reasons", "reasons": "популярная наука"},
        {"verdict": "reasons", "reasons": [{"id": "popular-science"}]},
        {"verdict": "no", "reasons": []},
        {"reasons": []},
    ],
)
def test_a_malformed_answer_item_fails_only_its_note_and_the_next_run_retries_it(
    setup: Setup, item: dict[str, Any]
) -> None:
    setup.model.answers[NOTE_INTEREST] = item
    assert setup.sort() == 3
    labels = setup.labels()
    assert (labels[_id(3)]["outcome"], labels[_id(3)]["cause"]) == ("failure", "answer_unparseable")
    assert sum(1 for label in labels.values() if label["outcome"] == "failure") == 1
    assert _reasons(labels[_id(1)]) == {"too-american": "Слишком американская история", "format": "сборник рецептов"}
    assert labels[_id(5)]["outcome"] == "no_reason"
    setup.model.answers[NOTE_INTEREST] = ANSWERS[NOTE_INTEREST]
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert setup.model.sorted_notes() == [NOTE_INTEREST]
    assert _reasons(setup.labels()[_id(3)]) == {"popular-science": "популярная наука"}


def test_a_failed_recheck_call_exits_3_shows_the_failures_and_changes_no_label(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    assert setup.sort() == 0
    first = setup.labels()
    setup.model.failing = {NOTE_INTEREST}
    capsys.readouterr()
    assert setup.sort("--recheck", "6") == 3
    out = capsys.readouterr().out
    assert "failures=0" in out
    assert "recheck_failed=6" in out
    assert "result=recheck_failed" in out
    recheck = setup.run_info()["recheck"]
    assert (recheck["sampled"], recheck["compared"], recheck["failed"]) == (6, 0, 6)
    assert setup.labels() == first


def test_a_recheck_larger_than_one_run_allows_is_refused_before_any_call(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 2)
    monkeypatch.setattr(reason_catalogue, "MAX_CALLS_PER_RUN", 3)
    assert setup.sort("--recheck", "7") == 2
    out = capsys.readouterr().out
    assert "reason_code=invalid_argument" in out
    assert "6" in out.split("error=", 1)[1]
    assert setup.model.requests == []
    assert not (setup.corpus / "reason-catalogue").exists()


def test_a_note_with_a_line_separator_is_sorted_reported_and_read_back_from_the_cache(
    setup: Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    note = "Это сборник рецептов,\u2028а кулинарию мы не издаём\u0085совсем."
    setup.model.answers[note] = {"verdict": "reasons", "reasons": [{"id": "format", "span": "сборник рецептов"}]}
    setup.write_corpus([*RECORDS, _record(11, "reject", note, "2026-09-10")])
    assert setup.sort() == 0
    label = setup.labels()[_id(11)]
    assert label["note"] == note
    assert _reasons(label) == {"format": "сборник рецептов"}
    capsys.readouterr()
    assert setup.report("--json") == 0
    assert json.loads(capsys.readouterr().out)["outcomes"]["total"] == TAKEN + 1
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert setup.model.requests == []


def test_the_newest_export_is_chosen_by_its_manifest(tmp_path: Path) -> None:
    for name, exported in (("2026-12-09-aaa", "2026-12-01T00:00:00"), ("2026-11-01-bbb", "2026-12-05T00:00:00")):
        (tmp_path / name).mkdir()
        (tmp_path / name / "manifest.json").write_text(json.dumps({"exported_at": exported}), encoding="utf-8")
    (tmp_path / "reason-catalogue-cache").mkdir()
    assert reason_catalogue.newest_corpus_dir(tmp_path) == tmp_path / "2026-11-01-bbb"


@pytest.mark.parametrize("action", ["draft", "sort", "report"])
def test_each_action_has_help(action: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["reason-catalogue", action, "--help"])
    assert stopped.value.code == 0
    assert "--corpus-dir" in capsys.readouterr().out


def test_the_repository_pin_is_readable_on_a_backend_without_tools_and_no_stage_sees_it() -> None:
    pin = load_reason_catalogue_model_pin()
    assert pin.backend in reason_catalogue.ALLOWED_BACKENDS
    assert set(load_stage_model_pins()) == {"extraction", "description", "adjudication"}


def test_no_other_module_imports_the_reason_catalogue() -> None:
    allowed = {"reason_catalogue.py", "reason_catalogue_report.py", "qualification.py"}
    importers = []
    for path in (REPO_ROOT / "autoscout").rglob("*.py"):
        if path.name in allowed and path.parent.name in ("autoscout", "cli"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(f"{node.module}.{alias.name}" for alias in node.names)]
            if any("reason_catalogue" in name for name in names):
                importers.append(str(path.relative_to(REPO_ROOT)))
    assert importers == []


def test_the_output_schemas_are_accepted_by_the_api_backends() -> None:
    claude_output_schema(reason_catalogue.SORT_SCHEMA)
    claude_output_schema(reason_catalogue.DRAFT_SCHEMA)


def test_an_item_number_answered_twice_fails_only_its_note_and_the_next_run_retries_it(setup: Setup) -> None:
    setup.model.answers[NOTE_INTEREST] = {"verdict": "no_reason", "reasons": []}
    setup.model.repeated = {NOTE_INTEREST: ANSWERS[NOTE_INTEREST]}
    assert setup.sort() == 3
    labels = setup.labels()
    assert (labels[_id(3)]["outcome"], labels[_id(3)]["cause"]) == ("failure", "answer_unparseable")
    assert sum(1 for label in labels.values() if label["outcome"] == "failure") == 1
    assert _reasons(labels[_id(1)]) == {"too-american": "Слишком американская история", "format": "сборник рецептов"}
    setup.model.answers[NOTE_INTEREST] = ANSWERS[NOTE_INTEREST]
    setup.model.repeated = {}
    setup.model.requests.clear()
    assert setup.sort() == 0
    assert setup.model.sorted_notes() == [NOTE_INTEREST]


def test_the_label_cache_is_readable_by_the_owner_only(setup: Setup) -> None:
    assert setup.sort() == 0
    cache = setup.corpus.parent / reason_catalogue.CACHE_DIR_NAME / reason_catalogue.CACHE_FILE
    assert cache.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("break_pair", ["labels_changed", "digest_missing"])
def test_report_refuses_labels_that_do_not_match_the_run_record(
    setup: Setup, capsys: pytest.CaptureFixture[str], break_pair: str
) -> None:
    assert setup.sort() == 0
    capsys.readouterr()
    assert setup.report() == 0
    assert "# Reason Catalogue report" in capsys.readouterr().out
    output = setup.corpus / reason_catalogue.OUTPUT_DIR_NAME
    if break_pair == "labels_changed":
        labels_path = output / reason_catalogue.LABELS_FILE
        lines = labels_path.read_text(encoding="utf-8").split("\n")
        labels_path.write_text("\n".join(lines[1:]), encoding="utf-8")
    else:
        run_info = setup.run_info()
        del run_info[reason_catalogue.LABELS_DIGEST_KEY]
        (output / reason_catalogue.RUN_FILE).write_text(json.dumps(run_info), encoding="utf-8")
    assert setup.report() == 2
    out = capsys.readouterr().out
    assert "reason_code=labels_incomplete" in out
    assert "run sort again" in out


@pytest.mark.parametrize("action", ["sort", "draft"])
def test_a_corpus_changed_after_its_manifest_is_refused_before_any_call(
    setup: Setup, capsys: pytest.CaptureFixture[str], action: str
) -> None:
    records_path = setup.corpus / "decisions.jsonl"
    records_path.write_text(records_path.read_text(encoding="utf-8").split("\n", 1)[1], encoding="utf-8")
    assert getattr(setup, action)() == 2
    assert "reason_code=no_corpus" in capsys.readouterr().out
    assert setup.model.requests == []


def test_git_ignores_the_default_draft_and_its_temporary_files_but_not_the_catalogue(tmp_path: Path) -> None:
    catalogue = reason_catalogue.DEFAULT_CATALOGUE
    draft = reason_catalogue.draft_path_for(catalogue)
    # A temporary name exactly as the helper makes it, created outside the repository.
    temporary = reason_catalogue._temporary_beside(tmp_path / draft.name, "")
    paths = [draft, draft.parent / temporary.name]

    def ignored(path: Path) -> bool:
        check = subprocess.run(["git", "-C", str(REPO_ROOT), "check-ignore", "-q", str(path)], check=False)
        assert check.returncode in (0, 1)
        return check.returncode == 0

    assert [ignored(path) for path in paths] == [True, True]
    assert not ignored(catalogue)

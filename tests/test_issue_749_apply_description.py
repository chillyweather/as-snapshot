"""``apply-description`` applies one Content Description to one book (#749).

Every case drives a full MVP run with a real state directory and then the
command line, on the State Store backend the suite runs under.
"""

from __future__ import annotations

import csv
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest
from built_once import copy_of_built
from state_store_support import fail_database_commits
from state_store_support import read_state
from state_store_support import seed_state
from state_store_support import state_snapshot

from autoscout import description_apply
from autoscout import feedback_finalization
from autoscout import review_rendering
from autoscout import safe_artifacts
from autoscout import state_store
from autoscout.__main__ import main
from autoscout.autobiographical_context import AUTOBIOGRAPHICAL_SUBJECT_CONTEXT_WARNING
from autoscout.candidate_identity import candidate_id_for
from autoscout.candidate_identity import empty_alias_table
from autoscout.cli import common as cli_common
from autoscout.cli.weekly import run_mvp
from autoscout.content_description import DESCRIPTION_BACKFILLED_STATUS
from autoscout.content_description import DESCRIPTION_BELOW_DEPTH_STATUS
from autoscout.content_description import DESCRIPTION_EDITOR_CORRECTED_STATUS
from autoscout.content_description import DESCRIPTION_FALLBACK
from autoscout.content_description import DESCRIPTION_GROUNDED_STATUS
from autoscout.content_description import current_english_description
from autoscout.content_description import description_provenance_record
from autoscout.description_apply import ApplyPaths
from autoscout.description_apply import ApplyRequest
from autoscout.description_apply import build_plan
from autoscout.description_apply import check_request
from autoscout.description_apply import read_inputs
from autoscout.description_diagnostics import record_final_description_facts
from autoscout.editorial_taste_profile import apply_soft_preferences
from autoscout.editorial_taste_profile import recorded_soft_preference_effects
from autoscout.feedback_finalization import FeedbackMarkerSeal
from autoscout.git_envelope import GUARD_FILENAME
from autoscout.pipeline import refresh_post_enrichment_artifacts
from autoscout.probable_duplicates import STATE_PROBABLE_DUPLICATE_DISMISSALS
from autoscout.review_rendering import assemble_cumulative_review
from autoscout.review_rendering import render_review
from autoscout.safe_artifacts import SafeArtifactRecoveryError
from autoscout.scouting_candidates import ScoutingCandidate
from autoscout.state_store import JSON_BACKEND
from autoscout.state_store import STATE_BACKEND_ENV
from autoscout.state_store import export_json
from autoscout.state_store import open_state_store
from autoscout.weekly_report import WeeklyReportStore
from autoscout.weekly_report import WeeklyReportTransactionInProgress

RUN_DATE = "2026-06-15"
TITLE = "Anytime Snacks"
KEY = "anytime snacks|anytime example"
OTHER = "The Patient Harbour"
TEXT = (
    "Автор рассказывает, как устроена повседневная работа портового города и почему его жители держатся за старые "
    "привычки. В основу книги легли интервью с докерами и архивные документы, собранные за двадцать лет."
)
SECOND_TEXT = (
    "Книга объясняет, как меняется отношение горожан к публичным пространствам и кто решает, чем займут пустующий "
    "склад. Автор сравнивает опыт нескольких городов и показывает цену ошибок, которые совершают планировщики."
)
RECIPES_TEXT = TEXT + " Отдельная глава собрана из семейных рецептов."
SOURCE = "https://example.test/publisher/anytime-snacks"
MARKER = ".feedback-finalization-marker.json"


def _book(title: str, **fields: Any) -> dict[str, Any]:
    slug = title.lower().replace(" ", "-")
    return {
        "title": title,
        "primary_authors": [f"{title.split()[0]} Example"],
        "source_url": f"https://example.test/books/{slug}",
        "signal_strength": "major media list",
        "candidate_category": "history",
        "evidence_note": "Included in a curated list of new books.",
        **fields,
    }


def _entry(ident: str, kind: str, **fields: Any) -> dict[str, Any]:
    entry = {
        "id": ident,
        "kind": kind,
        "scope": "topic",
        "subject": "кулинарные книги",
        "matching_terms": ["рецептов"],
        "verbatim_quote": "Сборники рецептов не нужны.",
        "provenance": "issue 749 fixture",
        "created_at": "2026-06-01",
        "created_by": "test",
        "status": "active",
    }
    if kind == "soft_preference":
        entry["direction"] = "negative"
    return {**entry, **fields}


SOFT = _entry("taste-0013", "soft_preference")
HARD = _entry("taste-0001", "hard_rule")


class Run:
    """One finished run and the command on it."""

    def __init__(self, tmp_path: Path, *entries: dict[str, Any], shared_dir: bool = False, **book: Any) -> None:
        self.root = tmp_path
        self.config = tmp_path / "sources.json"
        self.output = tmp_path / "runs"
        self.state = self.output if shared_dir else tmp_path / "state"
        self.text_file = tmp_path / "text.txt"
        if os.environ.get(STATE_BACKEND_ENV, JSON_BACKEND) != JSON_BACKEND:
            # The state lives in this test's own database, which a copy would not carry.
            Run._build(tmp_path, entries, shared_dir, book)
            return
        # The run is the same for the same profile and book: build it once per process
        # and give each test its own copy (#1341).
        key = ("issue-749-run", json.dumps([entries, shared_dir, book], sort_keys=True))
        copy_of_built(key, lambda directory: Run._build(directory, entries, shared_dir, book), tmp_path)

    @staticmethod
    def _build(tmp_path: Path, entries: tuple[dict[str, Any], ...], shared_dir: bool, book: dict[str, Any]) -> None:
        config = tmp_path / "sources.json"
        source = {
            "name": "Fixture Agent List",
            "family": "media/curated list",
            "url": "https://example.test/agent-list",
            "access_status": "open",
            "extraction_method": "fixture",
            "check_frequency": "weekly",
            "language": "en",
            "fixture_candidates": [_book(TITLE, **book), _book(OTHER, short_description="A history of a port city.")],
        }
        config.write_text(json.dumps({"run_date": RUN_DATE, "pilot_mode": True, "sources": [source]}), encoding="utf-8")
        output = tmp_path / "runs"
        state = output if shared_dir else tmp_path / "state"
        seed_state(state, editorial_profile={"entries": list(entries)})
        run_mvp(config, output, state)
        assert render_review(output, state, config_path=config) == 0
        export_json(state)

    def current(self) -> list[dict[str, Any]]:
        value: list[dict[str, Any]] = self.report("scouting-candidates.json")
        return value

    def report(self, name: str) -> Any:
        return json.loads((self.output / name).read_text(encoding="utf-8"))

    def write_report(self, name: str, value: Any) -> None:
        (self.output / name).write_text(
            json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    def history(self) -> list[dict[str, Any]]:
        value: list[dict[str, Any]] = read_state(self.state, "candidate_history")
        return value

    def latest(self) -> list[dict[str, Any]]:
        value: list[dict[str, Any]] = read_state(self.state, "latest_scouting_candidates")
        return value

    def change(self, **fields: Any) -> None:
        """Set fields of the book on every copy of it, as a stage does; ``None`` removes one."""

        def changed(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
            for record in records:
                if record["identity_key"] == KEY:
                    record.update(fields)
                    for name in [name for name, value in fields.items() if value is None]:
                        del record[name]
            return records

        self.write_report("scouting-candidates.json", changed(self.current()))
        seed_state(
            self.state, candidate_history=changed(self.history()), latest_scouting_candidates=changed(self.latest())
        )
        copy = self.output / "candidate-history.json"
        if copy.exists() and self.state != self.output:
            self.write_report("candidate-history.json", changed(self.report("candidate-history.json")))

    def describe(self, text: str, provenance: str, **fields: Any) -> None:
        record = description_provenance_record(KEY, text, provenance, applied_date=RUN_DATE, **fields)
        self.change(content_description=text, description_provenance=record)

    def seal(self) -> None:
        refresh_post_enrichment_artifacts(self.config, self.output, self.state)
        export_json(self.state)

    def marker_matches(self) -> bool:
        return bool(FeedbackMarkerSeal(self.output, open_state_store(self.state))._matched)

    def cli(
        self, capsys: pytest.CaptureFixture[str], *argv: str, text: str = TEXT, book: str = KEY, origin: str = "editor"
    ) -> tuple[int, dict[str, Any]]:
        self.text_file.write_text(text, encoding="utf-8")
        named = [] if "--number" in argv else ["--identity-key", book]
        capsys.readouterr()
        code = main(
            [
                "apply-description",
                *named,
                *argv,
                *("--origin", origin, "--text-file", str(self.text_file), "--config", str(self.config)),
                *("--state-dir", str(self.state), "--output-dir", str(self.output)),
            ]
        )
        out = capsys.readouterr().out
        return code, json.loads(out) if out.startswith("{") else {"out": out}

    def apply(self, capsys: pytest.CaptureFixture[str], *argv: str, **kwargs: Any) -> dict[str, Any]:
        code, preview = self.cli(capsys, *argv, **kwargs)
        assert code == 3, preview
        code, result = self.cli(capsys, *argv, "--confirmed-by-editor", "--digest", preview["digest"], **kwargs)
        assert (code, result["status"]) == (0, "applied"), result
        return result

    def plan_digest(self, text: str = TEXT) -> str:
        """The digest of the plan as it is now, also where the command refuses the preview."""
        self.text_file.write_text(text, encoding="utf-8")
        request = check_request(ApplyRequest(KEY, "", "editor", self.text_file))
        inputs = read_inputs(open_state_store(self.state), ApplyPaths(self.state, self.output, self.config))
        return build_plan(inputs, request, self.output, RUN_DATE).digest

    def everything(self) -> dict[str, Any]:
        """The bytes of every file of the run and the state, and the state database's content."""
        files = {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file() and path != self.text_file and ".sqlite3" not in path.name
        }
        return {**files, **state_snapshot(self.state)}

    def csv_rows(self) -> dict[str, dict[str, str]]:
        with (self.output / "editor-facing.csv").open(encoding="utf-8", newline="") as handle:
            return {row["Title"]: row for row in csv.DictReader(handle)}


def _one(records: list[dict[str, Any]], key: str = KEY) -> dict[str, Any]:
    (record,) = [record for record in records if record["identity_key"] == key]
    return record


# --- Which book -----------------------------------------------------------------------


def _number(run: Run, number: int) -> None:
    aliases = read_state(run.state, "candidate_identity_aliases")
    aliases["candidates"][_one(run.history())["candidate_id"]]["book_number"] = number
    seed_state(run.state, candidate_identity_aliases=aliases)


def test_the_book_is_named_by_key_candidate_id_alias_or_number(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    candidate_id = _one(run.history())["candidate_id"]
    _number(run, 41)
    aliases = read_state(run.state, "candidate_identity_aliases")
    retired = candidate_id_for("anytime snacks retold|anytime example")
    aliases["aliases"]["anytime snacks retold|anytime example"] = retired
    aliases["candidates"][retired] = {"candidate_id": retired, "redirect_to": candidate_id, "book_number": 77}
    aliases.update(version=2, redirects={retired: candidate_id}, durable_merges=aliases.get("durable_merges", []))
    seed_state(run.state, candidate_identity_aliases=aliases)

    digests = set()
    for name, matched_by in (
        (("--identity-key", KEY), "identity_key"),
        (("--identity-key", candidate_id), "durable_id"),
        (("--identity-key", "anytime snacks retold|anytime example"), "identity_key"),
        (("--number", "41"), "review_number"),
        (("--number", "#77"), "review_number"),
    ):
        kwargs: dict[str, Any] = {"book": name[1]} if name[0] == "--identity-key" else {}
        code, preview = run.cli(capsys, *(name if name[0] == "--number" else ()), **kwargs)
        assert code == 3
        book = preview["book"]
        assert (book["title"], book["candidate_id"], book["identity_key"]) == (TITLE, candidate_id, KEY)
        assert (book["number"], book["authors"], book["matched_by"]) == (41, ["Anytime Example"], matched_by)
        assert book["in_current_candidates"] is True
        digests.add(preview["digest"])
    # However the book is named, the confirmed call applies the same thing.
    assert len(digests) == 1
    assert "retired_review_number" in preview["book"]["resolution_warnings"]


@pytest.mark.parametrize(
    "argv", [("--identity-key", "no such book|nobody"), ("--number", "999"), ("--number", "first")]
)
def test_an_unknown_book_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: tuple[str, str]) -> None:
    run = Run(tmp_path)
    before = run.everything()
    book = {"book": argv[1]} if argv[0] == "--identity-key" else {}
    for extra in ((), ("--confirmed-by-editor", "--digest", "x")):
        code, result = run.cli(capsys, *(argv if argv[0] == "--number" else ()), *extra, **book)
        assert (code, result["reason_code"], result["description_saved"]) == (1, "book_not_found", False)
    assert run.everything() == before


def test_an_ambiguous_book_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    ids = [record["candidate_id"] for record in run.history()]
    short = ids[0][-8:]
    history = run.history()
    history[1]["candidate_id"] = history[1]["candidate_id"][:-8] + short
    seed_state(run.state, candidate_history=history)
    before = run.everything()
    code, result = run.cli(capsys, book=short)
    assert (code, result["reason_code"]) == (1, "book_ambiguous")
    assert len(result["alternatives"]) == 2
    assert run.everything() == before


def test_a_book_held_twice_by_the_current_candidates_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    run.write_report("scouting-candidates.json", [*run.current(), _one(run.current())])
    code, result = run.cli(capsys)
    assert (code, result["reason_code"]) == (1, "book_ambiguous")


# --- The request ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "text", "origin", "reason_code"),
    [
        ((), TEXT, "agent", "source_url_required"),
        (("--source-url", "ftp://example.test/a"), TEXT, "agent", "source_url_invalid"),
        (("--source-url", "example.test/a"), TEXT, "editor", "source_url_invalid"),
        (("--source-url", "https://user:secret@example.test/a"), TEXT, "agent", "source_url_invalid"),
        (("--source-url", "https://example.test/" + "a" * 600), TEXT, "agent", "source_url_invalid"),
        ((), "", "editor", "text_invalid"),
        ((), "Only English prose about a harbour.", "editor", "text_invalid"),
        ((), "Слово " * 600, "editor", "text_invalid"),
        ((), DESCRIPTION_FALLBACK, "editor", "text_is_placeholder"),
        ((), f"  {DESCRIPTION_FALLBACK}\n", "editor", "text_is_placeholder"),
        (("--confirmed-by-editor",), TEXT, "editor", "digest_required"),
    ],
)
def test_a_bad_request_is_refused_with_its_reason(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: tuple[str, ...],
    text: str,
    origin: str,
    reason_code: str,
) -> None:
    run = Run(tmp_path)
    before = run.everything()
    code, result = run.cli(capsys, *argv, text=text, origin=origin)
    assert (code, result["reason_code"], result["description_saved"]) == (2, reason_code, False)
    assert result["error"]
    assert run.everything() == before


def test_an_unreadable_text_file_and_a_damaged_run_file_are_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    (run.output / "scouting-candidates.json").write_text("{", encoding="utf-8")
    code, result = run.cli(capsys)
    assert (code, result["reason_code"]) == (2, "state_unreadable")
    run.text_file.write_bytes(b"\xff\xfe\x00")
    capsys.readouterr()
    argv = ["apply-description", "--identity-key", KEY, "--origin", "editor", "--text-file", str(run.text_file)]
    assert main([*argv, "--state-dir", str(run.state), "--output-dir", str(run.output)]) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == "text_file_unreadable"


@pytest.mark.parametrize(
    ("name", "value", "reason_code"),
    [
        ("scouting-candidates.json", [None], "state_unreadable"),
        ("hidden-by-rule.json", [None], "run_file_unreadable"),
        ("candidate-history.json", [None], "run_file_unreadable"),
        ("source-runs.json", ["text"], "run_file_unreadable"),
        ("internal-exclusions.json", {}, "run_file_unreadable"),
        ("grounded-description-stage.json", [], "run_file_unreadable"),
        ("run-summary.json", {"run_date": RUN_DATE}, "run_file_unreadable"),
    ],
)
def test_a_run_file_the_refresh_cannot_read_is_refused_before_anything_is_stored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, value: Any, reason_code: str
) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    whole = run.report(name) if (run.output / name).exists() else None
    run.write_report(name, [*whole, *value] if isinstance(whole, list) and isinstance(value, list) else value)
    before = run.everything()
    for extra in ((), ("--confirmed-by-editor", "--digest", preview["digest"])):
        code, result = run.cli(capsys, *extra)
        assert (code, result["reason_code"], result["description_saved"]) == (2, reason_code, False), result
    assert run.everything() == before


def _no_candidates(run: Run) -> None:
    (run.output / "scouting-candidates.json").unlink()


def _no_config(run: Run) -> None:
    run.config = run.root / "absent.json"


def _config_is_no_object(run: Run) -> None:
    run.config.write_text("[]", encoding="utf-8")


def _config_is_truncated(run: Run) -> None:
    run.config.write_text("{", encoding="utf-8")


def _config_names_a_missing_portfolio(run: Run) -> None:
    run.config.write_text(json.dumps({"weekly_portfolio": "absent.json"}), encoding="utf-8")


def _config_holds_a_bad_source(run: Run) -> None:
    run.config.write_text(json.dumps({"sources": ["text"]}), encoding="utf-8")


def _config_holds_a_bad_number(run: Run) -> None:
    run.config.write_text(json.dumps({"sources": [], "editor_row_target": "many"}), encoding="utf-8")


def _dismissals_are_damaged(run: Run) -> None:
    (run.state / STATE_PROBABLE_DUPLICATE_DISMISSALS).write_text("{}", encoding="utf-8")


@pytest.mark.parametrize(
    ("damage", "reason_code"),
    [
        (_no_candidates, "run_file_unreadable"),
        (_no_config, "config_unusable"),
        (_config_is_no_object, "config_unusable"),
        (_config_is_truncated, "config_unusable"),
        (_config_names_a_missing_portfolio, "config_unusable"),
        (_config_holds_a_bad_source, "config_unusable"),
        (_config_holds_a_bad_number, "config_unusable"),
        (_dismissals_are_damaged, "state_unreadable"),
    ],
)
def test_what_the_render_would_refuse_is_refused_before_anything_is_stored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], damage: Any, reason_code: str
) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    damage(run)
    # The confirmed call checks for itself, whatever the preview saw before.
    digest = run.plan_digest()
    before = run.everything()
    assert digest == preview["digest"] or damage is _no_candidates
    for extra in ((), ("--confirmed-by-editor", "--digest", digest)):
        code, result = run.cli(capsys, *extra)
        assert (code, result["reason_code"], result["description_saved"]) == (2, reason_code, False), result
    assert run.everything() == before


def test_a_book_is_applied_without_a_configuration(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    run.text_file.write_text(TEXT, encoding="utf-8")
    request, paths = ApplyRequest(KEY, "", "editor", run.text_file), ApplyPaths(run.state, run.output, None)
    digest = run.plan_digest()
    assert description_apply.apply_description(request, paths, confirmed_by_editor=True, digest=digest) == 0


@pytest.mark.json_backend_only("the database keeps no record that is not an object")
def test_a_damaged_latest_row_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    (run.state / "latest-scouting-candidates.json").write_text(json.dumps([*run.latest(), None]), encoding="utf-8")
    before = run.everything()
    for extra in ((), ("--confirmed-by-editor", "--digest", preview["digest"])):
        code, result = run.cli(capsys, *extra)
        assert (code, result["reason_code"]) == (2, "state_unreadable")
    assert run.everything() == before


# --- The preview ----------------------------------------------------------------------


def test_the_preview_writes_nothing_and_shows_what_is_stored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    run.describe(SECOND_TEXT, "grounded", evidence_basis=["https://example.test/old"], english_description="Old one.")
    before = run.everything()
    code, preview = run.cli(
        capsys, "--source-url", SOURCE, "--source-url", SOURCE, text=TEXT.replace(". ", ".\n\n  ", 1), origin="agent"
    )
    assert code == 3
    assert run.everything() == before
    assert (preview["status"], preview["confirmation_required"], preview["already_applied"]) == ("preview", True, False)
    assert preview["old"] == {
        "text": SECOND_TEXT,
        "provenance": "grounded",
        "applied_date": RUN_DATE,
        "sources": ["https://example.test/old"],
    }
    assert preview["new"] == {
        "text": TEXT,
        "provenance": "backfilled",
        "sources": [SOURCE],
        "text_normalised": True,
    }
    assert preview["warnings"] == []
    assert preview["stale"] == [{"what": "english_description", "effect": "reads as absent"}]
    assert len(preview["digest"]) == 64


def test_the_preview_warns_of_a_short_text_and_of_a_missing_subject_role(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path, candidate_category="memoir")
    _code, preview = run.cli(capsys, text="Короткий текст о книге.")
    short, memoir = preview["warnings"]
    assert (short["warning"], short["label"]) == ("below_depth_floor", DESCRIPTION_BELOW_DEPTH_STATUS)
    assert memoir["label"] == AUTOBIOGRAPHICAL_SUBJECT_CONTEXT_WARNING
    # The warning is the review's: the text is applied, and the review keeps showing it.
    run.apply(capsys, text="Короткий текст о книге.")
    rows, _summary = assemble_cumulative_review(run.current(), run.history(), [])
    row = next(row for row in rows if row["identity_key"] == KEY)
    assert row["autobiographical_subject_context_warning"] == AUTOBIOGRAPHICAL_SUBJECT_CONTEXT_WARNING
    assert row["description_depth_status"] == DESCRIPTION_BELOW_DEPTH_STATUS


def test_the_digest_does_not_depend_on_the_day(tmp_path: Path) -> None:
    run = Run(tmp_path, HARD)
    run.text_file.write_text(RECIPES_TEXT, encoding="utf-8")
    request = check_request(ApplyRequest(KEY, "", "editor", run.text_file))
    inputs = read_inputs(open_state_store(run.state), ApplyPaths(run.state, run.output, run.config))
    plans = [build_plan(inputs, request, run.output, day) for day in ("2026-06-30", "2026-07-01")]
    assert plans[0].digest == plans[1].digest
    assert plans[0].record_after["description_provenance"]["applied_date"] == "2026-06-30"


# --- The apply ------------------------------------------------------------------------


@pytest.mark.parametrize("shared_dir", [False, True])
@pytest.mark.parametrize(
    ("origin", "argv", "provenance", "status"),
    [
        ("editor", (), "editor-corrected", DESCRIPTION_EDITOR_CORRECTED_STATUS),
        ("agent", ("--source-url", SOURCE), "backfilled", DESCRIPTION_BACKFILLED_STATUS),
    ],
)
def test_every_copy_and_the_review_agree_and_other_books_are_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    shared_dir: bool,
    origin: str,
    argv: tuple[str, ...],
    provenance: str,
    status: str,
) -> None:
    run = Run(tmp_path, shared_dir=shared_dir)
    run.describe(SECOND_TEXT, "grounded", english_description="An older English text.")
    run.change(
        grounded_outcome="grounded",
        content_description_rejection_reason="fewer_than_two_agreeing_sources",
        description_not_yet_published_date=RUN_DATE,
    )
    other_key = next(record["identity_key"] for record in run.history() if record["identity_key"] != KEY)
    others = [_one(records, other_key) for records in (run.history(), run.current(), run.latest())]
    assert run.csv_rows()[TITLE]["Description"] != TEXT

    result = run.apply(capsys, *argv, origin=origin)

    assert (result["derived_reports"], result["review"], result["reason_code"]) == ("ok", "ok", "")
    copies = [run.history(), run.current(), run.latest()]
    if not shared_dir:
        copies.append(run.report("candidate-history.json"))
    for records in copies:
        book = _one(records)
        assert book["content_description"] == TEXT
        assert book["description_provenance"]["provenance"] == provenance
        assert book["description_provenance"]["evidence_basis"] == ([SOURCE] if argv else [])
        assert book["description_provenance"] == _one(run.history())["description_provenance"]
        assert current_english_description(book) == ""
        for stale in (
            "grounded_outcome",
            "content_description_rejection_reason",
            "description_not_yet_published_date",
        ):
            assert stale not in book
    assert [_one(records, other_key) for records in (run.history(), run.current(), run.latest())] == others
    row = run.csv_rows()[TITLE]
    assert (row["Description"], row["Description status"]) == (TEXT, status)
    assert TEXT in (run.output / "weekly-review.html").read_text(encoding="utf-8")
    summary = run.report("run-summary.json")
    assert summary["description_coverage"] == run.report("description-coverage.json")


def test_an_agent_text_never_replaces_the_editors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    run.apply(capsys)
    before = run.everything()
    for extra in ((), ("--confirmed-by-editor", "--digest", "x")):
        code, result = run.cli(capsys, "--source-url", SOURCE, *extra, text=SECOND_TEXT, origin="agent")
        assert (code, result["reason_code"]) == (1, "editor_text_protected")
    assert run.everything() == before

    _code, preview = run.cli(capsys, text=SECOND_TEXT)
    assert {"warning": "replaces_editor_text"} in preview["warnings"]
    run.apply(capsys, text=SECOND_TEXT)
    assert _one(run.history())["content_description"] == SECOND_TEXT
    # An agent's text can be replaced by either.
    run.describe(TEXT, "backfilled", evidence_basis=[SOURCE])
    run.apply(capsys, "--source-url", SOURCE, text=SECOND_TEXT, origin="agent")


def test_a_missing_run_copy_of_history_is_not_created(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    (run.output / "candidate-history.json").unlink()
    run.apply(capsys)
    assert not (run.output / "candidate-history.json").exists()


# --- The refreshes --------------------------------------------------------------------


def test_a_partial_risk_screen_concludes_and_the_priority_follows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    run.change(priority_label="A", visible_risk_status="", update_delta="unchanged")
    history = run.history()
    _one(history)["visible_risk_status"] = "no visible risk"
    seed_state(run.state, candidate_history=history)
    assert _one(run.current())["visible_risk_screen_coverage"]["coverage"] == "partial"
    text = TEXT + " Одна из глав посвящена LGBT сообществу."

    _code, preview = run.cli(capsys, text=text)
    effects = preview["effects"]
    assert effects["visible_risk"]["changes"] and effects["priority"] == {"before": "A", "after": "C", "changes": True}
    assert effects["visible_risk"]["after"]["status"] == "text check required"
    assert effects["update_label"]["update_delta"] == "changed"
    run.apply(capsys, text=text)

    for records in (run.history(), run.current(), run.latest()):
        book = _one(records)
        assert book["visible_risk_status"] == "text check required"
        assert book["visible_risk_screen_coverage"]["coverage"] == "screened"
        assert book["priority_label"] == "C"
    assert _one(run.current())["material_change_reasons"] == ["Visible Risk status changed"]
    assert _one(run.latest())["update_delta"] == "changed"
    assert _one(run.history())["last_material_change_date"] == RUN_DATE
    assert run.report("run-summary.json")["visible_risk_screen_coverage_counts"]["partial"] == 0
    assert run.report("run-summary.json")["update_delta_counts"]["changed"] == 1
    assert run.csv_rows()[TITLE]["Visible-risk status"] == "text check required"


def test_a_concluded_risk_screen_is_kept_and_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path, short_description="A history of small shops.")
    text = TEXT + " Одна из глав посвящена LGBT сообществу."
    before = _one(run.current())
    result = run.apply(capsys, text=text)
    assert {
        "what": "visible_risk_screen",
        "status": "no visible risk",
        "effect": "kept, not screened again with the new text",
    } in result["stale"]
    after = _one(run.current())
    for name in ("visible_risk_status", "visible_risk_comment", "visible_risk_screen_coverage"):
        assert after[name] == before[name]


def test_a_hard_rule_hide_is_previewed_and_applied(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path, HARD)
    assert run.report("run-summary.json")["editor_facing_count"] == 2
    _code, preview = run.cli(capsys, text=RECIPES_TEXT)
    hidden = preview["effects"]["hidden_by_hard_rule"]
    assert (hidden["before"], hidden["changes"], hidden["after"]["id"]) == (None, True, "taste-0001")
    assert "Сборники рецептов не нужны." in hidden["after"]["reason"]

    run.apply(capsys, text=RECIPES_TEXT)

    for records in (run.current(), run.latest()):
        assert [record["title"] for record in records] == [OTHER]
    book = _one(run.history())
    assert book["hidden_by_rule_id"] == "taste-0001"
    assert book["hidden_by_rule_reason"] == hidden["after"]["reason"]
    assert book["last_hidden_by_rule_date"] == RUN_DATE
    assert [record["identity_key"] for record in run.report("hidden-by-rule.json")] == [KEY]
    summary = run.report("run-summary.json")
    assert (summary["editor_facing_count"], summary["hidden_by_rule_count"]) == (1, 1)
    (effect,) = summary["editorial_taste_profile_effects"]
    assert (effect["match_count"], effect["hidden_count"], effect["status"]) == (1, 1, "matched")
    assert TITLE not in run.csv_rows()

    # A repeat counts nothing twice.
    code, _result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"], text=RECIPES_TEXT)
    assert code == 0
    assert run.report("run-summary.json") == summary


def test_a_hard_rule_also_hides_the_card_of_a_book_outside_the_current_candidates(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path, HARD)
    run.write_report("scouting-candidates.json", [row for row in run.current() if row["identity_key"] != KEY])
    _code, preview = run.cli(capsys, text=RECIPES_TEXT)
    assert preview["effects"]["refreshes"] == "waits_until_the_book_returns"
    assert preview["effects"]["hidden_by_hard_rule"]["after"]["id"] == "taste-0001"
    run.apply(capsys, text=RECIPES_TEXT)
    assert "hidden_by_rule_id" not in _one(run.history())
    assert TITLE not in run.csv_rows()


@pytest.mark.parametrize("current_row", [True, False])
@pytest.mark.parametrize("kept_in", ["state", "run"])
def test_the_preview_judges_an_excluded_book_as_the_review_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kept_in: str, current_row: bool
) -> None:
    """The card of an excluded book takes its title from the exclusion record, and a rule can match that alone."""
    run = Run(tmp_path, _entry("taste-0005", "hard_rule", matching_terms=["zebra"]))
    if current_row:
        # The review drops the current row of a book known to be fiction, and draws its history card.
        run.change(candidate_category="fiction")
    else:
        run.write_report("scouting-candidates.json", [row for row in run.current() if row["identity_key"] != KEY])
    exclusion = {
        "identity_key": KEY,
        "title": "Zebra Snacks",
        "exclusion_reason": "fiction",
        "exclusion_date": RUN_DATE,
    }
    if kept_in == "state":
        seed_state(run.state, excluded_candidate_history=[exclusion])
    else:
        run.write_report("internal-exclusions.json", [exclusion])
    assert render_review(run.output, run.state, config_path=run.config) == 0
    assert not {TITLE, "Zebra Snacks"} & set(run.csv_rows())

    result = run.apply(capsys)

    hidden = result["effects"]["hidden_by_hard_rule"]
    assert (hidden["changes"], hidden["before"]["id"], hidden["after"]["id"]) == (False, "taste-0005", "taste-0005")
    assert not {TITLE, "Zebra Snacks"} & set(run.csv_rows())


def test_an_exclusion_that_changes_the_previewed_effect_needs_a_new_preview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path, _entry("taste-0005", "hard_rule", matching_terms=["zebra"]))
    run.write_report("scouting-candidates.json", [row for row in run.current() if row["identity_key"] != KEY])
    _code, preview = run.cli(capsys)
    exclusion = {"identity_key": KEY, "title": "Zebra Snacks", "exclusion_reason": "fiction"}
    run.write_report("internal-exclusions.json", [exclusion])
    code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert (code, result["reason_code"]) == (1, "digest_mismatch")


def test_a_book_the_review_draws_no_card_for_is_not_previewed_as_newly_hidden(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path, HARD)
    run.write_report("scouting-candidates.json", [row for row in run.current() if row["identity_key"] != KEY])
    # A prize for a body of work names no book, so its record has no card.
    title = "Prix pour l'ensemble de son oeuvre"
    legacy = {"source_family": "award", "source_name": "Award", "source_url": "https://example.test/award"}
    run.change(title=title, source_evidence=[legacy], independent_signal_families=["award"], primary_signal=None)
    assert render_review(run.output, run.state, config_path=run.config) == 0
    assert title not in run.csv_rows()
    _code, preview = run.cli(capsys, text=RECIPES_TEXT)
    effects = preview["effects"]
    assert effects["has_review_card"] == {"before": False, "after": False, "changes": False}
    assert effects["hidden_by_hard_rule"]["changes"] is False


def _hide_by_editor(run: Run) -> None:
    seed_state(run.state, candidate_visibility=[{"identity_key": KEY, "visibility": "hidden"}])


def _retire_the_source(run: Run) -> None:
    config = json.loads(run.config.read_text(encoding="utf-8"))
    config["sources"][0].update(active=False, lifecycle_status="retired", retired_cards_hidden=True)
    run.config.write_text(json.dumps(config), encoding="utf-8")


def _hide_the_category(run: Run) -> None:
    config = json.loads(run.config.read_text(encoding="utf-8"))
    config["sources"][0].update(hidden_card_categories=["history"])
    run.config.write_text(json.dumps(config), encoding="utf-8")


def _decide_another_edition(run: Run) -> None:
    edition = {**_one(run.history()), "identity_key": "anytime snacks|a example", "editor_status": "reject"}
    edition["candidate_id"] = candidate_id_for(edition["identity_key"])
    seed_state(run.state, candidate_history=[*run.history(), edition])


def _keep_through_the_run(run: Run) -> None:
    """The run suppressed the book with a status that keeps its card after its source is retired."""
    _retire_the_source(run)
    run.write_report("suppressed-candidates.json", [{"identity_key": KEY, "editor_status": "interested"}])


def _keep_by_status(run: Run) -> None:
    _retire_the_source(run)
    records = run.history()
    _one(records)["editor_status"] = "interested"
    seed_state(run.state, candidate_history=records)


@pytest.mark.parametrize("current_row", [True, False])
@pytest.mark.parametrize(
    ("withhold", "shown"),
    [
        (_hide_by_editor, False),
        (_retire_the_source, False),
        (_hide_the_category, False),
        (_decide_another_edition, False),
        (_keep_by_status, True),
        (_keep_through_the_run, None),
    ],
)
def test_the_preview_shows_a_card_exactly_when_the_review_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], withhold: Any, shown: bool | None, current_row: bool
) -> None:
    run = Run(tmp_path, HARD)
    if not current_row:
        run.write_report("scouting-candidates.json", [row for row in run.current() if row["identity_key"] != KEY])
    withhold(run)
    if shown is None:
        # The run's suppression counts for a card outside the current candidates only.
        shown = not current_row
    assert render_review(run.output, run.state, config_path=run.config) == 0
    assert (KEY in {row["Candidate ID"] for row in run.csv_rows().values()}) is shown

    result = run.apply(capsys)
    assert result["effects"]["has_review_card"] == {"before": shown, "after": shown, "changes": False}
    result = run.apply(capsys, text=RECIPES_TEXT)

    effects = result["effects"]
    assert effects["has_review_card"] == {"before": shown, "after": False, "changes": shown}
    assert effects["hidden_by_hard_rule"]["changes"] is shown
    assert effects["removed_from_current_candidates"]["changes"] is current_row
    assert KEY not in {row["Candidate ID"] for row in run.csv_rows().values()}


def test_a_source_retired_after_the_preview_needs_a_new_preview(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    _retire_the_source(run)
    code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert (code, result["reason_code"]) == (1, "digest_mismatch")


def test_a_row_under_an_older_key_leaves_the_records_own_card_to_be_judged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The review draws both cards, so the book is hidden only when a rule matches both."""
    run = Run(tmp_path, _entry("taste-0005", "hard_rule", matching_terms=["zebra"]))
    rows = run.current()
    _one(rows).update(identity_key="zebra snacks|anytime example", title="Zebra Snacks")
    run.write_report("scouting-candidates.json", rows)
    _code, preview = run.cli(capsys)
    assert preview["book"]["in_current_candidates"] is True
    effects = preview["effects"]
    assert effects["removed_from_current_candidates"]["after"]["id"] == "taste-0005"
    assert (effects["hidden_by_hard_rule"]["after"], effects["has_review_card"]["after"]) == (None, True)
    run.apply(capsys)
    assert "Zebra Snacks" not in run.csv_rows()
    assert run.csv_rows()[TITLE]["Description"] == TEXT


def test_a_hard_rule_added_after_the_run_counts_each_hidden_book_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    other_key = next(record["identity_key"] for record in run.history() if record["identity_key"] != KEY)

    def counts() -> tuple[int, int, str]:
        (effect,) = run.report("run-summary.json")["editorial_taste_profile_effects"]
        return effect["match_count"], effect["hidden_count"], effect["status"]

    seed_state(run.state, editorial_profile={"entries": [HARD]})
    result = run.apply(capsys, text=RECIPES_TEXT)
    assert counts() == (1, 1, "matched")
    # A repeat counts nothing twice.
    code, _result = run.cli(capsys, "--confirmed-by-editor", "--digest", result["digest"], text=RECIPES_TEXT)
    assert (code, counts()) == (0, (1, 1, "matched"))
    run.apply(capsys, text=RECIPES_TEXT, book=other_key)
    assert counts() == (2, 2, "matched")


def test_a_book_a_later_hard_rule_matches_is_counted_when_an_apply_hides_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    other_key = next(record["identity_key"] for record in run.history() if record["identity_key"] != KEY)
    seed_state(run.state, editorial_profile={"entries": [{**HARD, "matching_terms": ["port city"]}]})
    for book, expected in ((KEY, (0, 0, "matched_nothing")), (other_key, (1, 1, "matched"))):
        run.apply(capsys, text=SECOND_TEXT, book=book)
        (effect,) = run.report("run-summary.json")["editorial_taste_profile_effects"]
        assert (effect["match_count"], effect["hidden_count"], effect["status"]) == expected


def test_replacing_the_last_adjudicated_description_removes_the_provenance_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    run.describe(SECOND_TEXT, "agent-adjudicated", evidence_basis=[SOURCE, SOURCE + "/2"])
    summary = run.report("run-summary.json")
    record_final_description_facts(summary, {}, run.history())
    assert summary["description_provenance_counts"]["agent-adjudicated"] == 1
    run.write_report("run-summary.json", summary)
    run.apply(capsys)
    assert "description_provenance_counts" not in run.report("run-summary.json")


def test_a_soft_preference_is_applied_once(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path, SOFT)
    result = run.apply(capsys, text=RECIPES_TEXT)
    assert result["effects"]["priority"] == {"before": "C", "after": "D", "changes": True}
    for records in (run.history(), run.current(), run.latest()):
        assert _one(records)["priority_label"] == "D"
        assert _one(records)["editorial_profile_notes"].count("Soft preference taste-0013") == 1
    (effect,) = run.report("run-summary.json")["editorial_taste_profile_effects"]
    assert (effect["match_count"], effect["priority_steps_caused"], effect["notes_count"]) == (1, 1, 1)

    # A second text that still matches is judged from the priority before the nudge.
    result = run.apply(capsys, text=SECOND_TEXT + " В книге много рецептов.")
    assert result["effects"]["priority"]["changes"] is False
    assert _one(run.current())["priority_label"] == "D"
    assert _one(run.current())["editorial_profile_notes"].count("Soft preference taste-0013") == 1
    # A text that no longer matches gives the nudge back.
    run.apply(capsys, text=TEXT)
    assert _one(run.current())["priority_label"] == "C"
    assert not _one(run.history())["editorial_profile_notes"]


def test_the_other_books_are_not_judged_again(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    other = next(record for record in run.current() if record["identity_key"] != KEY)
    # Rules that match the other book, added after the run judged it.
    rules = [
        _entry("taste-0002", "hard_rule", matching_terms=["port city"]),
        _entry("taste-0003", "soft_preference", matching_terms=["port city"]),
    ]
    seed_state(run.state, editorial_profile={"entries": rules})
    run.apply(capsys)
    assert _one(run.current(), other["identity_key"]) == other
    assert run.report("hidden-by-rule.json") == []
    effects = {effect["id"]: effect for effect in run.report("run-summary.json")["editorial_taste_profile_effects"]}
    assert (effects["taste-0003"]["match_count"], effects["taste-0003"]["priority_steps_caused"]) == (0, 0)


@pytest.mark.parametrize("latest_row", [True, False])
def test_a_book_outside_the_current_candidates_changes_in_history_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], latest_row: bool
) -> None:
    run = Run(tmp_path, SOFT)
    run.write_report("scouting-candidates.json", [row for row in run.current() if row["identity_key"] != KEY])
    if not latest_row:
        seed_state(run.state, latest_scouting_candidates=[row for row in run.latest() if row["identity_key"] != KEY])
    result = run.apply(capsys, text=RECIPES_TEXT)
    assert result["book"]["in_current_candidates"] is False
    assert result["effects"]["refreshes"] == "waits_until_the_book_returns"
    assert not result["effects"]["priority"]["changes"] and not result["effects"]["visible_risk"]["changes"]
    assert [row["title"] for row in run.current()] == [OTHER]
    assert _one(run.history())["content_description"] == RECIPES_TEXT
    assert _one(run.history())["priority_label"] == "C"
    latest = [row for row in run.latest() if row["identity_key"] == KEY]
    assert [row["content_description"] for row in latest] == ([RECIPES_TEXT] if latest_row else [])
    assert run.csv_rows()[TITLE]["Description"] == RECIPES_TEXT


def test_the_notes_give_the_effects_the_application_reported() -> None:
    def book(text: str) -> ScoutingCandidate:
        return ScoutingCandidate({"title": text, "priority_label": "C", "content_description": text})

    candidates = [book("Сборник рецептов"), book("Рецептов и портов"), book("История порта"), book("Ничего")]
    candidates[2].data["priority_label"] = "D"
    profile = {
        "entries": [
            SOFT,
            _entry("taste-0014", "soft_preference", matching_terms=["порта"]),
            _entry("taste-0015", "soft_preference", matching_terms=["портов"], direction="positive"),
            _entry("taste-0016", "soft_preference", matching_terms=["звёзды"]),
        ]
    }
    effects = apply_soft_preferences(candidates, profile)
    assert recorded_soft_preference_effects([candidate.data for candidate in candidates], profile) == effects
    assert {name: effect["match_count"] for name, effect in effects.items()} == {
        "taste-0013": 2,
        "taste-0014": 1,
        "taste-0015": 1,
        "taste-0016": 0,
    }


# --- Confirming exactly what was previewed --------------------------------------------


def _record_changed(run: Run) -> None:
    run.change(editor_note="A new note.")


def _row_changed(run: Run) -> None:
    rows = run.current()
    _one(rows)["independent_signal_count"] = 9
    run.write_report("scouting-candidates.json", rows)


def _hard_rule_added(run: Run) -> None:
    seed_state(run.state, editorial_profile={"entries": [SOFT, HARD]})


def _preference_revoked(run: Run) -> None:
    revoked = {
        **SOFT,
        "status": "revoked",
        "revoked_at": "2026-06-16",
        "revoked_by": "test",
        "revocation_reason": "No longer wanted.",
    }
    seed_state(run.state, editorial_profile={"entries": [revoked]})


def _preference_reworded(run: Run) -> None:
    seed_state(run.state, editorial_profile={"entries": [{**SOFT, "verbatim_quote": "Другие слова."}]})


@pytest.mark.parametrize(
    "change", [_record_changed, _row_changed, _hard_rule_added, _preference_revoked, _preference_reworded]
)
def test_a_change_between_preview_and_confirmation_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: Any
) -> None:
    run = Run(tmp_path, SOFT)
    _code, preview = run.cli(capsys, text=RECIPES_TEXT)
    change(run)
    before = run.everything()
    code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"], text=RECIPES_TEXT)
    assert (code, result["reason_code"], result["description_saved"]) == (1, "digest_mismatch", False)
    assert run.everything() == before


def test_another_text_origin_or_source_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys, "--source-url", SOURCE, origin="agent")
    confirm = ("--confirmed-by-editor", "--digest", preview["digest"])
    before = run.everything()
    for argv, kwargs in (
        (("--source-url", SOURCE), {"origin": "agent", "text": SECOND_TEXT}),
        (("--source-url", SOURCE + "/2"), {"origin": "agent"}),
        (("--source-url", SOURCE), {"origin": "editor"}),
    ):
        code, result = run.cli(capsys, *argv, *confirm, **kwargs)
        assert (code, result["reason_code"]) == (1, "digest_mismatch")
    assert run.everything() == before


def test_a_change_made_inside_the_confirmed_call_is_never_overwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan is computed again inside the store transaction that writes it."""
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    real, calls = description_apply.read_inputs, []

    def read(store: Any, output_dir: Path) -> Any:
        calls.append(store)
        inputs = real(store, output_dir)
        if len(calls) == 2:
            _one(inputs.history)["editor_note"] = "Written by another command."
        return inputs

    monkeypatch.setattr(description_apply, "read_inputs", read)
    before = run.everything()
    code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert (code, result["reason_code"], len(calls)) == (1, "digest_mismatch", 2)
    assert run.everything() == before


def test_unrelated_changes_do_not_invalidate_the_preview(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path, SOFT)
    _code, preview = run.cli(capsys)
    seed_state(
        run.state,
        editorial_profile={"entries": [SOFT, _entry("taste-0050", "hard_rule", matching_terms=["звёзды"])]},
        pending_editor_rows=[{"identity_key": KEY, "Editor Status": "interested", "Editor Note": "Беру."}],
    )
    code, _result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert code == 0


def test_a_confirmed_call_is_refused_during_a_weekly_run_and_a_preview_is_not(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".git").mkdir()
    run = Run(tmp_path)
    (tmp_path / GUARD_FILENAME).write_text(str(os.getppid()))
    # The run rewrites the report file by file.
    run.write_report("source-runs.json", [None])
    before = run.everything()
    code, preview = run.cli(capsys)
    assert code == 3
    code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert code == 6 and "reason_code=weekly_run_in_progress" in result["out"]
    assert run.everything() == before


def test_a_weekly_run_that_starts_while_the_call_waits_refuses_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    confirm = ("--confirmed-by-editor", "--digest", preview["digest"])
    before = run.everything()
    with monkeypatch.context() as patched:
        patched.setattr(cli_common, "weekly_run_in_progress", lambda _state_dir: True)
        early = run.cli(capsys, *confirm)
    # The run starts before the report is taken, and between that and the write.
    for answers in ([True], [False, True]):
        with monkeypatch.context() as patched:
            patched.setattr(description_apply, "weekly_run_in_progress", lambda _state_dir, left=answers: left.pop(0))
            late = run.cli(capsys, *confirm)
        assert late == early
        assert (late[0], "reason_code=weekly_run_in_progress" in late[1]["out"]) == (6, True)
        assert run.everything() == before
    assert run.cli(capsys, *confirm)[0] == 0


def test_the_state_is_exported_only_when_the_description_is_stored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    real, exports = state_store.export_json, []

    def export(state_dir: Path, *args: Any, **kwargs: Any) -> Any:
        exports.append(state_dir)
        if len(exports) == 1:
            raise OSError("no space left on device")
        return real(state_dir, *args, **kwargs)

    _code, preview = run.cli(capsys)
    confirm = ("--confirmed-by-editor", "--digest", preview["digest"])
    monkeypatch.setattr(state_store, "export_json", export)
    for argv, kwargs, expected in (
        (("--confirmed-by-editor", "--digest", "x"), {}, 1),
        (confirm, {"text": DESCRIPTION_FALLBACK}, 2),
        (confirm, {"book": "no such book|nobody"}, 1),
    ):
        code, _result = run.cli(capsys, *argv, **kwargs)
        assert (code, exports) == (expected, [])
    code, result = run.cli(capsys, *confirm)
    assert (code, result["description_saved"], len(exports)) == (1, True, 1)
    # The repeat after the failed export stores nothing and still exports.
    code, result = run.cli(capsys, *confirm)
    assert (code, result["status"], len(exports)) == (0, "already_applied", 2)
    with monkeypatch.context() as patched:
        patched.setattr(description_apply, "render_review", lambda *_args, **_kwargs: 1)
        code, _result = run.cli(capsys, *confirm)
    assert (code, len(exports)) == (5, 3)


def test_two_applies_at_once_both_reach_the_review(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    other_key = next(record["identity_key"] for record in run.history() if record["identity_key"] != KEY)
    _code, other = run.cli(capsys, book=other_key, text=SECOND_TEXT)
    second_file = tmp_path / "second.txt"
    second_file.write_text(SECOND_TEXT, encoding="utf-8")
    codes: list[int] = []

    def apply_other() -> None:
        codes.append(
            description_apply.apply_description(
                ApplyRequest(other_key, "", "editor", second_file),
                ApplyPaths(run.state, run.output, run.config),
                confirmed_by_editor=True,
                digest=other["digest"],
            )
        )

    second = threading.Thread(target=apply_other)
    real = review_rendering.build_html_review
    real_lock = safe_artifacts._lock_pair_descriptor
    at_the_lock = threading.Event()

    def lock(descriptor: int) -> None:
        if threading.current_thread() is second:
            at_the_lock.set()
        real_lock(descriptor)

    def build(*args: Any, **kwargs: Any) -> str:
        # The first render has read the state and not written the review yet.
        if second.ident is None:
            second.start()
            # The second apply has reached the lock the first one holds: it waits there until the first is done.
            # Waiting on it, not on a fixed two seconds, is the same order of events (#1341).
            assert at_the_lock.wait(timeout=60)
        return real(*args, **kwargs)

    _code, preview = run.cli(capsys)
    monkeypatch.setattr(review_rendering, "build_html_review", build)
    monkeypatch.setattr(safe_artifacts, "_lock_pair_descriptor", lock)
    code = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])[0]
    second.join(timeout=60)
    assert (code, codes) == (0, [0])
    html = (run.output / "weekly-review.html").read_text(encoding="utf-8")
    assert TEXT in html and SECOND_TEXT in html
    rows = run.csv_rows()
    assert (rows[TITLE]["Description"], rows[OTHER]["Description"]) == (TEXT, SECOND_TEXT)


# --- Interruptions and repeats --------------------------------------------------------


def test_a_repeat_changes_no_canonical_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path, SOFT)
    result = run.apply(capsys, text=RECIPES_TEXT)
    before = run.everything()

    class Tomorrow(description_apply.date):  # type: ignore[misc]
        @classmethod
        def today(cls) -> Any:
            return cls(2040, 1, 1)

    monkeypatch.setattr(description_apply, "date", Tomorrow)
    code, repeat = run.cli(capsys, "--confirmed-by-editor", "--digest", result["digest"], text=RECIPES_TEXT)
    assert (code, repeat["status"]) == (0, "already_applied")
    assert run.everything() == before
    code, preview = run.cli(capsys, text=RECIPES_TEXT)
    assert (code, preview["already_applied"], preview["confirmation_required"]) == (3, True, False)


@pytest.mark.parametrize("step", ["refresh_reports", "render_review"])
def test_a_failure_after_the_durable_write_is_reported_and_a_repeat_finishes_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    run = Run(tmp_path, HARD)
    _code, preview = run.cli(capsys, text=RECIPES_TEXT)
    confirm = ("--confirmed-by-editor", "--digest", preview["digest"])

    def fail(*_args: Any, **_kwargs: Any) -> Any:
        raise SystemExit(1)

    with monkeypatch.context() as patched:
        patched.setattr(description_apply, step, fail)
        code, result = run.cli(capsys, *confirm, text=RECIPES_TEXT)
    reason = {"refresh_reports": "derived_refresh_failed", "render_review": "render_failed"}[step]
    assert (code, result["status"], result["reason_code"]) == (5, "applied", reason)
    assert result["description_saved"] is True
    assert _one(run.history())["content_description"] == RECIPES_TEXT

    code, result = run.cli(capsys, *confirm, text=RECIPES_TEXT)
    assert (code, result["status"], result["reason_code"]) == (0, "already_applied", "")
    summary = run.report("run-summary.json")
    assert (summary["editor_facing_count"], summary["hidden_by_rule_count"]) == (1, 1)
    assert summary["editorial_taste_profile_effects"][0]["hidden_count"] == 1
    assert TITLE not in run.csv_rows()


def test_a_failed_render_returns_its_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    monkeypatch.setattr(description_apply, "render_review", lambda *_args, **_kwargs: 1)
    code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert (code, result["reason_code"]) == (5, "render_failed")


@pytest.mark.parametrize("shared_dir", [False, True])
@pytest.mark.parametrize("failing", ["files", "state"])
def test_a_failed_publish_leaves_nothing_half_done(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    failing: str,
    shared_dir: bool,
) -> None:
    run = Run(tmp_path, HARD, shared_dir=shared_dir)
    run.seal()
    _code, preview = run.cli(capsys, text=RECIPES_TEXT)
    confirm = ("--confirmed-by-editor", "--digest", preview["digest"])
    before = run.everything()
    with monkeypatch.context() as patched:

        def fail(*_args: Any, **_kwargs: Any) -> None:
            raise OSError("no space left on device")

        if failing == "files":
            patched.setattr(description_apply, "publish_bundle", fail)
        else:
            from autoscout.state_store import json_backend

            patched.setattr(json_backend, "publish_bundle", fail)
            fail_database_commits(patched)
        code, result = run.cli(capsys, *confirm, text=RECIPES_TEXT)
    assert (code, result["reason_code"], result["description_saved"]) == (1, "publish_failed", False)
    assert run.everything() == before
    code, result = run.cli(capsys, *confirm, text=RECIPES_TEXT)
    assert (code, result["status"]) == (0, "applied")


def test_files_the_failed_state_commit_could_not_put_back_keep_the_report_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    run.seal()
    _code, preview = run.cli(capsys)
    confirm = ("--confirmed-by-editor", "--digest", preview["digest"])
    published = {name: (run.output / name).read_bytes() for name in ("scouting-candidates.json", MARKER)}
    real_replace = os.replace

    def replace(source: Any, destination: Any) -> None:
        if str(source).endswith(".rollback") and Path(destination).name == "scouting-candidates.json":
            raise OSError("input/output error")
        real_replace(source, destination)

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("no space left on device")

    with monkeypatch.context() as patched:
        from autoscout.state_store import json_backend

        patched.setattr(json_backend, "publish_bundle", fail)
        fail_database_commits(patched)
        patched.setattr(os, "replace", replace)
        code, result = run.cli(capsys, *confirm)

    assert (code, result["reason_code"], result["description_saved"]) == (1, "publish_not_restored", False)
    # The other files are back, and the version that could not be put back is kept.
    assert (run.output / MARKER).read_bytes() == published[MARKER]
    (kept,) = run.output.glob(".scouting-candidates.json.*.rollback")
    assert kept.read_bytes() == published["scouting-candidates.json"]
    code, result = run.cli(capsys, *confirm)
    assert (code, result["reason_code"]) == (1, "weekly_report_transaction_in_progress")


# --- The feedback marker and pending feedback -----------------------------------------


def test_a_matching_marker_still_matches_and_a_repeat_run_does_not_scout_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path, HARD)
    run.seal()
    assert run.marker_matches()
    sealed = run.report(MARKER)
    for text in (TEXT, RECIPES_TEXT):
        run.apply(capsys, text=text)
        assert run.marker_matches()
    assert run.report(MARKER) != sealed
    before = run.everything()
    run_mvp(run.config, run.output, run.state)
    assert run.everything() == before


def test_a_stale_marker_stays_stale_and_a_missing_one_stays_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    run.write_report(MARKER, {"finalization_version": 1, "snapshot_digest": "old", "state_guard": "old"})
    stale = (run.output / MARKER).read_bytes()
    run.apply(capsys)
    assert (run.output / MARKER).read_bytes() == stale
    (run.output / MARKER).unlink()
    run.apply(capsys, text=SECOND_TEXT)
    assert not (run.output / MARKER).exists()


def test_a_truncated_marker_matches_nothing_and_is_left_as_it_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = Run(tmp_path)
    run.seal()
    for damaged, text in ((b'{"snapshot_digest": "ab', TEXT), (b"\xff\xfe", SECOND_TEXT)):
        (run.output / MARKER).write_bytes(damaged)
        run.apply(capsys, text=text)
        assert (run.output / MARKER).read_bytes() == damaged


def test_pending_feedback_is_kept_and_still_consumed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    run.seal()
    pending = [
        {"identity_key": KEY, "Editor Status": "interested", "Editor Note": "Беру.", "Decision date": "2026-06-16"}
    ]
    seed_state(run.state, pending_editor_rows=pending)
    run.apply(capsys)
    assert read_state(run.state, "pending_editor_rows") == pending
    run_mvp(run.config, run.output, run.state)
    book = _one(run.history())
    assert (book["editor_status"], book["content_description"]) == ("interested", TEXT)


def test_a_report_being_written_refuses_the_apply(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    (run.output / ".weekly-report-transaction.json").write_text("{}", encoding="utf-8")
    before = run.everything()
    code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert (code, result["reason_code"]) == (1, "weekly_report_transaction_in_progress")
    assert run.everything() == before


@pytest.mark.parametrize("step", ["read_inputs", "refresh_reports", "record_review_facts"])
def test_the_report_is_held_from_the_read_to_the_refreshed_reports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    run = Run(tmp_path)
    run.seal()
    _code, preview = run.cli(capsys)
    pending = [{"identity_key": KEY, "Editor Status": "interested", "Editor Note": "Беру."}]
    seed_state(run.state, pending_editor_rows=pending)
    real, refused = getattr(description_apply, step), []

    def finalize_first(*args: Any, **kwargs: Any) -> Any:
        result = real(*args, **kwargs)
        # Another command finalizes the feedback after this step's read and before its write.
        with pytest.raises(WeeklyReportTransactionInProgress):
            run_mvp(run.config, run.output, run.state)
        refused.append(step)
        return result

    with monkeypatch.context() as patched:
        patched.setattr(description_apply, step, finalize_first)
        code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert (code, result["status"]) == (0, "applied"), result
    assert refused
    assert read_state(run.state, "pending_editor_rows") == pending
    run_mvp(run.config, run.output, run.state)
    book = _one(run.history())
    assert (book["editor_status"], book["content_description"]) == ("interested", TEXT)


def test_a_decision_finalized_before_the_report_is_taken_is_not_overwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    run.seal()
    _code, preview = run.cli(capsys)
    seed_state(
        run.state,
        pending_editor_rows=[{"identity_key": KEY, "Editor Status": "interested", "Editor Note": "Беру."}],
    )
    real = description_apply.bundle_write_lock

    def finalize_first(*paths: Path) -> Any:
        run_mvp(run.config, run.output, run.state)
        return real(*paths)

    monkeypatch.setattr(description_apply, "bundle_write_lock", finalize_first)
    code, result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert (code, result["reason_code"]) == (1, "digest_mismatch")
    book = _one(run.history())
    assert book["editor_status"] == "interested"
    assert book.get("content_description") != TEXT


def test_feedback_never_writes_a_report_read_before_an_apply(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path, HARD)
    run.seal()
    pending = [{"identity_key": KEY, "Editor Status": "interested", "Editor Note": "Беру."}]
    seed_state(run.state, pending_editor_rows=pending)
    real = feedback_finalization._apply_feedback_to_candidates

    def apply_first(*args: Any, **kwargs: Any) -> Any:
        run.apply(capsys, text=RECIPES_TEXT)
        return real(*args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(feedback_finalization, "_apply_feedback_to_candidates", apply_first)
        with pytest.raises(WeeklyReportTransactionInProgress):
            feedback_finalization.attempt_finalization(run.output, run.state, RUN_DATE)
    assert [row["title"] for row in run.current()] == [OTHER]
    assert read_state(run.state, "pending_editor_rows") == pending
    # The refusal left the report free.
    assert feedback_finalization.attempt_finalization(run.output, run.state, RUN_DATE) == "applied"
    book = _one(run.history())
    assert (book["editor_status"], book["content_description"]) == ("interested", RECIPES_TEXT)


@pytest.mark.parametrize("changed_after", [False, True])
def test_feedback_keeps_the_seal_of_an_apply_that_changed_history_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, changed_after: bool
) -> None:
    run = Run(tmp_path)
    run.write_report("scouting-candidates.json", [row for row in run.current() if row["identity_key"] != KEY])
    _hide_by_editor(run)
    run.seal()
    assert render_review(run.output, run.state, config_path=run.config) == 0
    (other,) = [row["identity_key"] for row in run.current()]
    pending = [{"identity_key": other, "Editor Status": "interested", "Editor Note": "Беру."}]
    seed_state(run.state, pending_editor_rows=pending)
    real = feedback_finalization._apply_feedback_to_candidates
    report_files = [run.output / name for name in ("scouting-candidates.json", "editor-facing.csv")]
    resealed: list[Any] = []

    def apply_first(*args: Any, **kwargs: Any) -> Any:
        before = [path.read_bytes() for path in report_files]
        run.apply(capsys)
        # Only Candidate History and the marker tell that the text was applied.
        assert [path.read_bytes() for path in report_files] == before
        assert run.marker_matches()
        resealed.append(run.report(MARKER))
        if changed_after:
            seed_state(run.state, editorial_profile={"entries": [SOFT]})
        return real(*args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(feedback_finalization, "_apply_feedback_to_candidates", apply_first)
        assert feedback_finalization.attempt_finalization(run.output, run.state, RUN_DATE) == "applied"
    assert _one(run.history(), other)["editor_status"] == "interested"
    assert _one(run.history())["content_description"] == TEXT
    assert read_state(run.state, "pending_editor_rows") == []
    # A state nobody checked is never sealed.
    assert run.marker_matches() is not changed_after
    assert changed_after or run.report(MARKER) == resealed[0]


@pytest.mark.json_backend_only("the database locks the whole read and write")
def test_another_books_record_written_meanwhile_is_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    real = description_apply.FeedbackMarkerSeal

    def seal(*args: Any) -> Any:
        history = run.history()
        next(record for record in history if record["identity_key"] != KEY)["editor_note"] = "Written meanwhile."
        open_state_store(run.state).replace(state_store.Collection.CANDIDATE_HISTORY, history)
        return real(*args)

    monkeypatch.setattr(description_apply, "FeedbackMarkerSeal", seal)
    code, _result = run.cli(capsys, "--confirmed-by-editor", "--digest", preview["digest"])
    assert code == 0
    (other,) = [record for record in run.history() if record["identity_key"] != KEY]
    assert (other["editor_note"], _one(run.history())["content_description"]) == ("Written meanwhile.", TEXT)


def test_only_files_that_were_not_restored_keep_the_report_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    _code, preview = run.cli(capsys)
    confirm = ("--confirmed-by-editor", "--digest", preview["digest"])

    def fail(error: Exception) -> tuple[int, dict[str, Any]]:
        def publish(*_args: Any, **_kwargs: Any) -> None:
            raise error

        with monkeypatch.context() as patched:
            patched.setattr(description_apply, "publish_bundle", publish)
            return run.cli(capsys, *confirm)

    report = WeeklyReportStore(run.output)
    for error, reason_code, closed in (
        (OSError("no space left on device"), "publish_failed", False),
        (SafeArtifactRecoveryError("bundle recovery failed"), "publish_not_restored", True),
    ):
        code, result = fail(error)
        assert (code, result["reason_code"], report.transaction_in_progress()) == (1, reason_code, closed)


def test_the_core_refuses_a_directory_that_does_not_exist(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    paths = ApplyPaths(tmp_path / "none", tmp_path, None)
    text_file = tmp_path / "text.txt"
    text_file.write_text(TEXT, encoding="utf-8")
    assert description_apply.apply_description(ApplyRequest(KEY, "", "editor", text_file), paths) == 2
    assert json.loads(capsys.readouterr().out)["reason_code"] == "directory_not_found"
    assert not (tmp_path / "none").exists()


# --- The renderer ---------------------------------------------------------------------

STAGE_TEXT = "Книга о реках, мостах и ночных поездах."


def _rendered(
    provenance: str,
    stage_outcome: str = "",
    *,
    persisted_outcome: str = "",
    csv_row: dict[str, str] | None = None,
) -> dict[str, Any]:
    candidate_id = candidate_id_for(KEY)
    record: dict[str, Any] = {
        "candidate_id": candidate_id,
        "identity_key": KEY,
        "title": TITLE,
        "primary_authors": ["Anytime Example"],
        "source_evidence": [],
        "content_description": TEXT,
        "description_provenance": description_provenance_record(
            KEY, TEXT, provenance, evidence_basis=[SOURCE, SOURCE + "/2"], applied_date=RUN_DATE
        ),
    }
    if persisted_outcome:
        record["grounded_outcome"] = persisted_outcome
    stage = None
    if stage_outcome:
        succeeded = stage_outcome in {"grounded", "single_source"}
        stage = {
            "outcomes": [
                {
                    "candidate_id": candidate_id,
                    "identity_key": KEY,
                    "outcome": stage_outcome,
                    "reason_code": "" if succeeded else "fewer_than_two_agreeing_sources",
                    "content_description": STAGE_TEXT if succeeded else "",
                }
            ]
        }
    rows, summary = assemble_cumulative_review(
        [{**record, "update_delta": "new"}],
        [record],
        [{"Candidate ID": KEY, **csv_row}] if csv_row else [],
        grounded_description_stage=stage,
    )
    return {**rows[0], "stage_counts": summary["description_stage_counts"]}


@pytest.mark.parametrize(
    "stage_outcome", ["", "grounded", "single_source", "attempted_no_description", "not_attempted"]
)
@pytest.mark.parametrize("persisted_outcome", ["", "grounded"])
@pytest.mark.parametrize(
    ("provenance", "status"),
    [("editor-corrected", DESCRIPTION_EDITOR_CORRECTED_STATUS), ("backfilled", DESCRIPTION_BACKFILLED_STATUS)],
)
def test_an_operators_text_wins_over_every_stage_result(
    provenance: str, status: str, persisted_outcome: str, stage_outcome: str
) -> None:
    row = _rendered(provenance, stage_outcome, persisted_outcome=persisted_outcome)
    assert (row["description"], row["content_description"], row["description_status"]) == (TEXT, TEXT, status)
    assert row["description_stage_outcome"] == row["description_stage_reason"] == ""
    assert not any(row["stage_counts"].values())


@pytest.mark.parametrize("provenance", ["grounded", "agent-adjudicated", "pm-deal-logline", "codex-generated"])
def test_a_grounded_stage_result_still_replaces_any_other_text(provenance: str) -> None:
    assert _rendered(provenance, "grounded")["description"] == STAGE_TEXT


def test_a_grounded_text_of_this_run_renders_as_grounded() -> None:
    row = _rendered("grounded", "grounded", persisted_outcome="grounded")
    assert (row["description"], row["description_status"]) == (STAGE_TEXT, DESCRIPTION_GROUNDED_STATUS)


def test_the_csv_drops_what_described_the_replaced_text() -> None:
    previous = {
        "Description reason": "Нет источников",
        "Description provenance": "Источники из проверенного списка",
        "Description depth": DESCRIPTION_BELOW_DEPTH_STATUS,
    }
    row = _rendered("editor-corrected", "attempted_no_description", csv_row=previous)["editor_row"]
    assert row["Description reason"] == ""
    assert "Description provenance" not in row and "Description depth" not in row


OLD_KEY = "anytime snacks an older title|anytime example"


def _rendered_under_an_older_key(provenance: str, *, by_alias: bool) -> dict[str, Any]:
    candidate_id = candidate_id_for(KEY)
    record = {
        "candidate_id": candidate_id,
        "identity_key": KEY,
        "title": TITLE,
        "primary_authors": ["Anytime Example"],
        "source_evidence": [],
        "editor_note": "A note of the record.",
        "content_description": TEXT,
        "description_provenance": description_provenance_record(KEY, TEXT, provenance, applied_date=RUN_DATE),
    }
    row_id = candidate_id_for(OLD_KEY) if by_alias else candidate_id
    row = {
        "candidate_id": row_id,
        "identity_key": OLD_KEY,
        "title": "Anytime Snacks: An Older Title",
        "primary_authors": ["Anytime Example"],
        "source_evidence": [],
        "update_delta": "new",
    }
    aliases = empty_alias_table()
    if by_alias:
        aliases["aliases"] = {KEY: candidate_id, OLD_KEY: candidate_id}
        aliases["candidates"] = {candidate_id: {"candidate_id": candidate_id}}
    outcome = {
        "candidate_id": row_id,
        "identity_key": OLD_KEY,
        "outcome": "grounded",
        "content_description": STAGE_TEXT,
    }
    rows, _summary = assemble_cumulative_review(
        [row], [record], [], grounded_description_stage={"outcomes": [outcome]}, aliases=aliases
    )
    (rendered,) = [item for item in rows if item["identity_key"] == OLD_KEY]
    # The record's own card is drawn as it was, and only the description crosses the keys.
    (card,) = [item for item in rows if item["identity_key"] == KEY]
    assert (card["description"], card["editor_note"], rendered["editor_note"]) == (TEXT, "A note of the record.", "")
    return rendered


@pytest.mark.parametrize("by_alias", [False, True])
def test_an_operators_text_wins_on_a_row_under_an_older_key_of_its_book(by_alias: bool) -> None:
    row = _rendered_under_an_older_key("editor-corrected", by_alias=by_alias)
    assert (row["description"], row["description_status"]) == (TEXT, DESCRIPTION_EDITOR_CORRECTED_STATUS)
    row = _rendered_under_an_older_key("grounded", by_alias=by_alias)
    assert (row["description"], row["description_status"]) == (STAGE_TEXT, DESCRIPTION_GROUNDED_STATUS)

"""The Reason Catalogue command: sort the editor's notes into her own reasons (Issue #1351).

A Developer tool that reads a decision corpus export (#929) and never writes
state. ``draft`` asks a model for a proposed catalogue from the notes of the
ranking benchmark's development period; the Developer edits it and saves it as
``configs/reason-catalogue.json``. ``sort`` labels every note with text against
that catalogue, caching each label, and writes the Note Labels and a report
beside the corpus export, in the Git-ignored ``data/decision-corpus/``.
``report`` prints that report again without a model call.

The editor's notes go to the model by Dima's decision of 2026-12-07. Nothing
this module produces reaches a scorer or a matcher: no other module of
``autoscout`` imports it, and the model input holds only note text and the
editor status of that decision. No reason takes effect anywhere; that is PRD
#895, through the editor's confirmation in ``editorial-profile add``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import random
import re
import tempfile
from collections.abc import Callable
from collections.abc import Iterable
from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from dataclasses import field
from pathlib import Path
from queue import SimpleQueue
from typing import Any
from typing import cast

from autoscout.codex_model_pin import CLAUDE_API_BACKEND
from autoscout.codex_model_pin import OPENCODE_GO_BACKEND
from autoscout.codex_model_pin import CodexModelPin
from autoscout.codex_model_pin import ModelPinError
from autoscout.codex_model_pin import load_reason_catalogue_model_pin
from autoscout.decision_corpus import MANIFEST_FILE
from autoscout.decision_corpus import RECORDS_FILE
from autoscout.feedback_dimensions import is_bare_refusal
from autoscout.model_client import ClaudeApiClient
from autoscout.model_client import ModelCallResult
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelRequest
from autoscout.model_client import model_client_for
from autoscout.model_client import recording_model_usage
from autoscout.ranking_benchmark import HELD_OUT_FROM
from autoscout.reason_catalogue_report import build_report
from autoscout.reason_catalogue_report import render_report
from autoscout.repository_root import repository_root

CATALOGUE_FORMAT_VERSION = 1
DEFAULT_CATALOGUE = Path("configs/reason-catalogue.json")
DEFAULT_CORPUS_ROOT = Path("data/decision-corpus")
OUTPUT_DIR_NAME = "reason-catalogue"
CACHE_DIR_NAME = "reason-catalogue-cache"
CACHE_FILE = "labels.jsonl"
LABELS_FILE = "note-labels.jsonl"
RUN_FILE = "run.json"
REPORT_MD = "report.md"
REPORT_JSON = "report.json"
# The run record's digest of the Note Labels written with it.
LABELS_DIGEST_KEY = "labels_sha256"

# Fixed cost bounds: notes per sorting call, and calls per run, recheck included.
BATCH_SIZE = 20
MAX_CALLS_PER_RUN = 100
# Sorting calls that run at once.
PARALLEL_CALLS = 4
# The draft sends every development note at once; above this it is refused, never cut.
DRAFT_INPUT_MAX_CHARS = 300_000
CALL_TIMEOUT_SECONDS = 600.0
SORT_MAX_OUTPUT = 32_000
DRAFT_MAX_OUTPUT = 32_000
# A catalogue field that contains a whole note of at least this many characters,
# verbatim, carries note text and is refused. Shorter notes are left alone on
# purpose: the editor's one- or two-word notes are category words a reason's
# name may legitimately be.
NOTE_LEAK_MIN_CHARS = 30
# The pin's backend must give the model no tools.
ALLOWED_BACKENDS = (OPENCODE_GO_BACKEND, CLAUDE_API_BACKEND)
# The pin file; None reads configs/codex-model-pin.json.
PIN_PATH: Path | None = None

GROUPS = ("rejection", "interest")
REASON_FIELDS = ("id", "group", "name_en", "name_ru", "definition")
_REASON_ID = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

PERIOD_DEVELOPMENT = "development"
PERIOD_HELD_OUT = "held_out"
PERIOD_UNDATED = "undated"

OUTCOME_REASONS = "reasons"
OUTCOME_NO_REASON = "no_reason"
OUTCOME_UNCLEAR = "unclear"
OUTCOME_FAILURE = "failure"

CAUSE_MODEL_UNCLEAR = "model_said_unclear"
CAUSE_UNKNOWN_REASON = "unknown_reason"
CAUSE_SPAN_NOT_IN_NOTE = "span_not_in_note"
CAUSE_UNPARSEABLE = "answer_unparseable"
CAUSE_MISSING = "missing_from_answer"
CAUSE_CEILING = "call_ceiling_reached"
CAUSE_INCONSISTENT = "answer_inconsistent"

# The model's verdict on one note: it states reasons, it states none, or it cannot be read.
VERDICT_REASONS = "reasons"
VERDICT_NO_REASON = "no_reason"
VERDICT_UNREADABLE = "unreadable"
VERDICTS = (VERDICT_REASONS, VERDICT_NO_REASON, VERDICT_UNREADABLE)

PURPOSE_DRAFT = "reason_catalogue_draft"
PURPOSE_SORT = "reason_catalogue_sort"
PURPOSE_RECHECK = "reason_catalogue_recheck"

EXIT_DONE = 0
EXIT_REFUSED = 2
EXIT_FAILURES = 3
EXIT_CEILING = 4

SORT_PROMPT = """\
You sort a book editor's notes into the reasons of a closed catalogue.

catalogue.json lists the reasons: each has an id, a group (rejection or interest), \
a name in English and in Russian, and a definition. notes.json lists the items: each \
has an item number, the editor's decision about one book (editor_status) and her note \
on that decision, often dictated speech in Russian.

For every item, answer with its item number, a verdict and the reasons:
- verdict "reasons": the note states one or more reasons of the catalogue. List each \
with the catalogue id and the span: the words of the note that state that reason, \
copied exactly, character for character, from the note.
- verdict "no_reason": the note can be read but states none of the catalogue's \
reasons, for example a bare "no". The reasons list is empty.
- verdict "unreadable": the note cannot be read on its own, because it refers to \
another row or book of the review by its number, or dictation left it unreadable. \
This is rare. The reasons list is empty.

Use only ids from the catalogue. Never invent a reason, never paraphrase a span, and \
never guess from the decision alone. A note may state several reasons. Answer every \
item exactly once: the answer has as many items as notes.json.
"""

# The schema template: a call sends it with the catalogue's ids as the only allowed reason ids (sort_schema).
SORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["item", "verdict", "reasons"],
                "properties": {
                    "item": {"type": "integer"},
                    "verdict": {"type": "string", "enum": list(VERDICTS)},
                    "reasons": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["id", "span"],
                            "properties": {"id": {"type": "string"}, "span": {"type": "string"}},
                        },
                    },
                },
            },
        }
    },
}

DRAFT_PROMPT = """\
notes.json lists a book editor's notes on her decisions about books offered to her \
publishing house, each with the decision (editor_status). Most are dictated speech \
in Russian.

Propose a short catalogue of her recurring reasons: the reasons she gives again and \
again, not one-off remarks. Put reasons for turning a book down in the group rejection \
and reasons for taking an interest in the group interest. For each reason give an id \
in lowercase kebab-case, a short name in English (name_en) and in Russian (name_ru), \
and a one-sentence definition in English that says when a note states this reason.

Do not quote the notes: no name and no definition may copy a note.
"""

DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["reasons"],
    "properties": {
        "reasons": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": list(REASON_FIELDS),
                "properties": {
                    "id": {"type": "string"},
                    "group": {"type": "string", "enum": list(GROUPS)},
                    "name_en": {"type": "string"},
                    "name_ru": {"type": "string"},
                    "definition": {"type": "string"},
                },
            },
        }
    },
}


class ReasonCatalogueRefusal(Exception):
    """The command refused before any model call; ``code`` is its reason code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def jsonl_records(text: str) -> list[str]:
    """The non-empty lines of a JSONL text, split on record newlines only.

    ``str.splitlines`` also splits on U+2028, U+0085, form feed and others,
    which a note written with ``ensure_ascii=False`` may hold.
    """
    return [line for line in text.split("\n") if line.strip()]


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sort_prompt_version() -> str:
    """The digest of the sorting prompt and its schema template: a change of either is a new version.

    The template has no catalogue ids, so a new catalogue alone keeps the
    prompt version; the catalogue version is a key of the cache on its own.
    """
    return _digest(SORT_PROMPT + _canonical(SORT_SCHEMA))[:16]


def draft_prompt_version() -> str:
    """The digest of the drafting prompt and its output schema."""
    return _digest(DRAFT_PROMPT + _canonical(DRAFT_SCHEMA))[:16]


def note_digest(editor_status: str, note: str) -> str:
    """The key of one note: its editor status and its text."""
    return _digest(_canonical([editor_status, note]))


def period_of(decision_date: str | None) -> str:
    """The ranking benchmark's period a decision belongs to."""
    if not decision_date:
        return PERIOD_UNDATED
    return PERIOD_DEVELOPMENT if str(decision_date)[:10] < HELD_OUT_FROM else PERIOD_HELD_OUT


# -- The corpus -----------------------------------------------------------------


@dataclass(frozen=True)
class Note:
    """One decided book's latest note with text, as the corpus holds it."""

    candidate_id: str
    decision_date: str | None
    editor_status: str
    note: str

    @property
    def period(self) -> str:
        return period_of(self.decision_date)

    @property
    def digest(self) -> str:
        return note_digest(self.editor_status, self.note)


@dataclass(frozen=True)
class Corpus:
    directory: Path
    manifest: dict[str, Any]
    notes: tuple[Note, ...]
    all_note_texts: tuple[str, ...]
    not_labelled: int


def is_taken(record: dict[str, Any]) -> bool:
    """Whether a record's note is one the command labels: text in her words, not a bare refusal."""
    note = str(record.get("editor_note") or "")
    if not note.strip():
        return False
    if record.get("note_type") in ("no_note", "bare_refusal"):
        return False
    return not is_bare_refusal(note)


def newest_corpus_dir(root: Path) -> Path | None:
    """The export under *root* with the newest ``exported_at``; only directories with a manifest count."""
    best: tuple[str, str] | None = None
    chosen: Path | None = None
    if not root.is_dir():
        return None
    for directory in root.iterdir():
        manifest_path = directory / MANIFEST_FILE
        if not directory.is_dir() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(manifest, dict):
            continue
        key = (str(manifest.get("exported_at") or ""), directory.name)
        if best is None or key > best:
            best, chosen = key, directory
    return chosen


def resolve_corpus_dir(corpus_dir: Path | None) -> Path:
    """The export directory to read, or a refusal; the location is judged before anything is read.

    ``sort`` writes note text inside the corpus directory and beside it, so a
    corpus directory inside the repository must sit directly under the
    Git-ignored ``data/decision-corpus/``. One outside the repository is allowed.
    """
    root = repository_root().resolve()
    if corpus_dir is None:
        found = newest_corpus_dir(root / DEFAULT_CORPUS_ROOT)
        if found is None:
            raise ReasonCatalogueRefusal("no_corpus", f"no decision corpus export under {DEFAULT_CORPUS_ROOT}")
        corpus_dir = found
    resolved = corpus_dir.resolve()
    inside_repository = resolved == root or root in resolved.parents
    if inside_repository and resolved.parent != (root / DEFAULT_CORPUS_ROOT).resolve():
        raise ReasonCatalogueRefusal(
            "corpus_dir_not_allowed",
            f"inside the repository a corpus directory must sit directly under {DEFAULT_CORPUS_ROOT}/, "
            "because sort writes note text beside it and only that directory is ignored by Git",
        )
    return resolved


def load_corpus(corpus_dir: Path) -> Corpus:
    """Read one export; refuse a missing or unreadable one."""
    try:
        manifest = json.loads((corpus_dir / MANIFEST_FILE).read_text(encoding="utf-8"))
        data = (corpus_dir / RECORDS_FILE).read_bytes()
        records = [json.loads(line) for line in jsonl_records(data.decode("utf-8"))]
    except (OSError, ValueError) as exc:
        raise ReasonCatalogueRefusal("no_corpus", f"the decision corpus in {corpus_dir.name} is unreadable") from exc
    if not isinstance(manifest, dict) or not all(isinstance(record, dict) for record in records):
        raise ReasonCatalogueRefusal("no_corpus", f"the decision corpus in {corpus_dir.name} is unreadable")
    # The exporter's records_sha256 is the digest of these bytes; a mismatch is a broken or changing export.
    if manifest.get("records_sha256") != hashlib.sha256(data).hexdigest():
        raise ReasonCatalogueRefusal(
            "no_corpus",
            f"the decision corpus in {corpus_dir.name} does not match its manifest; export the corpus again",
        )
    notes = []
    for record in records:
        if is_taken(record):
            date = record.get("decision_date")
            notes.append(
                Note(
                    candidate_id=str(record.get("candidate_id") or ""),
                    decision_date=str(date) if date else None,
                    editor_status=str(record.get("editor_status") or ""),
                    note=str(record.get("editor_note")),
                )
            )
    texts = tuple(str(record.get("editor_note") or "") for record in records if str(record.get("editor_note") or ""))
    return Corpus(corpus_dir, manifest, tuple(notes), texts, len(records) - len(notes))


# -- The catalogue -------------------------------------------------------------


@dataclass(frozen=True)
class Catalogue:
    reasons: tuple[dict[str, str], ...]

    @property
    def version(self) -> str:
        """The digest of the five fields of every reason, sorted by id: order and extra keys do not count."""
        return _digest(_canonical(sorted(self.reasons, key=lambda reason: reason["id"])))

    @property
    def ids(self) -> set[str]:
        return {reason["id"] for reason in self.reasons}


def _collapse(text: str) -> str:
    return " ".join(str(text).split())


def leaked_note_fields(reason: dict[str, Any], note_texts: Iterable[str]) -> list[str]:
    """The text fields of *reason* that hold a whole note of 30 or more characters verbatim."""
    long_notes = {collapsed for collapsed in map(_collapse, note_texts) if len(collapsed) >= NOTE_LEAK_MIN_CHARS}
    leaked = []
    for name in ("name_en", "name_ru", "definition"):
        value = _collapse(str(reason.get(name, "")))
        if any(note in value for note in long_notes):
            leaked.append(name)
    return leaked


def reason_problems(reasons: Any) -> list[str]:
    """What is wrong with a list of reasons, field by field; empty when it is a valid catalogue."""
    if not isinstance(reasons, list) or not reasons:
        return ["reasons must be a non-empty list"]
    problems = []
    seen: set[str] = set()
    for index, reason in enumerate(reasons):
        where = f"reasons[{index}]"
        if not isinstance(reason, dict):
            problems.append(f"{where} is not an object")
            continue
        reason_id = reason.get("id")
        if not isinstance(reason_id, str) or not _REASON_ID.match(reason_id):
            problems.append(f"{where}.id is not kebab-case")
        elif reason_id in seen:
            problems.append(f"{where}.id {reason_id} is not unique")
        else:
            seen.add(reason_id)
        if reason.get("group") not in GROUPS:
            problems.append(f"{where}.group must be rejection or interest")
        for name in ("name_en", "name_ru", "definition"):
            value = reason.get(name)
            if not isinstance(value, str) or not value.strip():
                problems.append(f"{where}.{name} must be a non-empty string")
    return problems


def parse_catalogue(document: Any, note_texts: Iterable[str]) -> Catalogue:
    """Return the catalogue *document* declares, or refuse it with what is wrong."""
    if not isinstance(document, dict):
        raise ReasonCatalogueRefusal("catalogue_invalid", "the catalogue is not a JSON object")
    problems = []
    if document.get("format_version") != CATALOGUE_FORMAT_VERSION:
        problems.append(f"format_version must be {CATALOGUE_FORMAT_VERSION}")
    reasons: list[dict[str, Any]] = document.get("reasons") or []
    problems += reason_problems(document.get("reasons"))
    if not problems:
        texts = list(note_texts)
        for reason in reasons:
            for name in leaked_note_fields(reason, texts):
                problems.append(f"reason {reason['id']}: {name} holds a whole note verbatim")
    if problems:
        raise ReasonCatalogueRefusal("catalogue_invalid", "; ".join(problems))
    return Catalogue(tuple({name: reason[name] for name in REASON_FIELDS} for reason in reasons))


def load_catalogue(path: Path, note_texts: Iterable[str]) -> Catalogue:
    if not path.is_file():
        raise ReasonCatalogueRefusal("no_catalogue", f"no Reason Catalogue at {path.name}; run draft first")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReasonCatalogueRefusal("catalogue_invalid", f"{path.name} is not readable JSON") from exc
    return parse_catalogue(document, note_texts)


def draft_path_for(catalogue_path: Path) -> Path:
    return catalogue_path.with_name(f"{catalogue_path.stem}.draft.json")


def check_draft_path(draft_path: Path) -> None:
    """Refuse a draft inside the repository anywhere but directly under ``configs/``, the place Git ignores it.

    An untracked draft elsewhere in the checkout would make the weekly run's
    preflight refuse a dirty working tree. A draft outside the repository is allowed.
    """
    root = repository_root().resolve()
    resolved = draft_path.resolve()
    inside_repository = resolved == root or root in resolved.parents
    if inside_repository and resolved.parent != (root / DEFAULT_CATALOGUE.parent).resolve():
        raise ReasonCatalogueRefusal(
            "draft_path_not_allowed",
            f"a draft inside the repository must sit in {DEFAULT_CATALOGUE.parent}/, where Git ignores it",
        )


# -- The model -----------------------------------------------------------------


def load_pin() -> CodexModelPin:
    """The command's pin, on a backend that gives the model no tools, or a refusal."""
    try:
        pin = load_reason_catalogue_model_pin(PIN_PATH)
    except ModelPinError as exc:
        raise ReasonCatalogueRefusal("pin_invalid", str(exc)) from exc
    if pin.backend not in ALLOWED_BACKENDS:
        raise ReasonCatalogueRefusal(
            "pin_backend_not_allowed",
            f"the reason_catalogue pin is on {pin.backend}; only {' or '.join(ALLOWED_BACKENDS)} give the model no tools",
        )
    return pin


def pin_record(pin: CodexModelPin) -> dict[str, str]:
    return {"backend": pin.backend, "model": pin.model, "reasoning_effort": pin.reasoning_effort}


def api_client_for(pin: CodexModelPin) -> ClaudeApiClient:
    """The client of a pin ``load_pin`` accepted: both allowed backends run on ``ClaudeApiClient``."""
    return cast(ClaudeApiClient, model_client_for(pin))


def call_model(
    client: ClaudeApiClient,
    pin: CodexModelPin,
    prompt: str,
    files: dict[str, Any],
    schema: dict[str, Any],
    *,
    purpose: str,
    max_output_tokens: int,
) -> ModelCallResult:
    """One call through *client* with *files* as input files in a temporary directory outside the repository."""
    with tempfile.TemporaryDirectory(prefix="autoscout-reason-catalogue-") as temporary:
        working_dir = Path(temporary)
        for name, content in files.items():
            (working_dir / name).write_text(json.dumps(content, ensure_ascii=False, indent=1), encoding="utf-8")
        schema_path = working_dir / "output-schema.json"
        schema_path.write_text(json.dumps(schema), encoding="utf-8")
        request = ModelRequest(
            prompt=prompt,
            response_path=working_dir / "answer.json",
            model=pin.model,
            reasoning_effort=pin.reasoning_effort,
            working_dir=working_dir,
            output_schema_path=schema_path,
            web_search=False,
            isolated=True,
            input_files=tuple(files),
            max_output_tokens=max_output_tokens,
            purpose=purpose,
        )
        return client.run(request, timeout=CALL_TIMEOUT_SECONDS)


def failure_cause(result: ModelCallResult) -> str:
    return str(result.failure.value or result.status.value)


# -- Sorting -------------------------------------------------------------------


@dataclass(frozen=True)
class Label:
    """The outcome of one note against the catalogue."""

    outcome: str
    reasons: tuple[dict[str, str], ...] = ()
    cause: str = ""
    dropped: tuple[dict[str, str], ...] = ()

    def as_record(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "reasons": [dict(reason) for reason in self.reasons],
            "cause": self.cause or None,
            "dropped": [dict(item) for item in self.dropped],
        }

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Label:
        return cls(
            outcome=str(record["outcome"]),
            reasons=tuple(dict(reason) for reason in record.get("reasons") or []),
            cause=str(record.get("cause") or ""),
            dropped=tuple(dict(item) for item in record.get("dropped") or []),
        )

    @property
    def reason_ids(self) -> frozenset[str]:
        return frozenset(reason["id"] for reason in self.reasons)


def judge_item(note: str, item: dict[str, Any], catalogue_ids: set[str]) -> Label:
    """Decide one note's outcome from a well-formed answer item: code, not the model, keeps a reason.

    A verdict that disagrees with its reasons list is a failure: code never
    guesses what the model meant. So is a note whose every reason was dropped.
    """
    verdict, reasons = item["verdict"], item["reasons"]
    if (verdict == VERDICT_REASONS) != bool(reasons):
        return Label(OUTCOME_FAILURE, cause=CAUSE_INCONSISTENT)
    if verdict == VERDICT_UNREADABLE:
        return Label(OUTCOME_UNCLEAR, cause=CAUSE_MODEL_UNCLEAR)
    if verdict == VERDICT_NO_REASON:
        return Label(OUTCOME_NO_REASON)
    kept: list[dict[str, str]] = []
    dropped: list[dict[str, str]] = []
    for reason in reasons:
        reason_id, span = reason["id"], reason["span"].strip()
        if reason_id not in catalogue_ids:
            dropped.append({"id": reason_id, "cause": CAUSE_UNKNOWN_REASON})
        elif not span or span not in note:
            dropped.append({"id": reason_id, "cause": CAUSE_SPAN_NOT_IN_NOTE})
        elif reason_id not in {kept_reason["id"] for kept_reason in kept}:
            kept.append({"id": reason_id, "span": span})
    if kept:
        return Label(OUTCOME_REASONS, tuple(kept), dropped=tuple(dropped))
    cause = "+".join(sorted({drop["cause"] for drop in dropped}))
    return Label(OUTCOME_FAILURE, cause=cause, dropped=tuple(dropped))


def item_is_well_formed(item: dict[str, Any]) -> bool:
    """Whether an answer item has the schema's shape: one of the verdicts and a list of {id, span} strings."""
    reasons = item.get("reasons")
    if item.get("verdict") not in VERDICTS or not isinstance(reasons, list):
        return False
    return all(
        isinstance(reason, dict) and isinstance(reason.get("id"), str) and isinstance(reason.get("span"), str)
        for reason in reasons
    )


def _answer_items(payload: Any) -> dict[int, dict[str, Any] | None] | None:
    """The answer's items by number; a number answered more than once maps to None, an unusable answer."""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return None
    items: dict[int, dict[str, Any] | None] = {}
    for item in payload["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("item"), int) or isinstance(item.get("item"), bool):
            return None
        items[item["item"]] = None if item["item"] in items else item
    return items


def sort_schema(catalogue: Catalogue) -> dict[str, Any]:
    """The schema sent with a sorting call: the template, with the catalogue's ids as a reason's only ids."""
    schema = copy.deepcopy(SORT_SCHEMA)
    reason = schema["properties"]["items"]["items"]["properties"]["reasons"]["items"]
    reason["properties"]["id"] = {"type": "string", "enum": sorted(catalogue.ids)}
    return schema


@dataclass(frozen=True)
class BatchLabels:
    """The labels of one batch; ``answered`` is false when the call failed as a whole."""

    labels: dict[str, Label]
    answered: bool


def call_batch(
    client: ClaudeApiClient, pin: CodexModelPin, catalogue: Catalogue, batch: list[Note], purpose: str
) -> ModelCallResult:
    """One sorting call for a batch of distinct notes; it touches nothing of the run."""
    files = {
        "catalogue.json": {"reasons": [dict(reason) for reason in catalogue.reasons]},
        "notes.json": {
            "items": [
                {"item": number, "editor_status": note.editor_status, "note": note.note}
                for number, note in enumerate(batch, start=1)
            ]
        },
    }
    schema = sort_schema(catalogue)
    return call_model(client, pin, SORT_PROMPT, files, schema, purpose=purpose, max_output_tokens=SORT_MAX_OUTPUT)


def judge_batch(catalogue: Catalogue, batch: list[Note], result: ModelCallResult) -> BatchLabels:
    """Every note of a batch gets an outcome from its call's result, failures included."""
    if result.status is not ModelCallStatus.ANSWERED:
        cause = failure_cause(result)
        return BatchLabels({note.digest: Label(OUTCOME_FAILURE, cause=cause) for note in batch}, answered=False)
    items = _answer_items(result.payload)
    if items is None:
        return BatchLabels({note.digest: Label(OUTCOME_FAILURE, cause=CAUSE_UNPARSEABLE) for note in batch}, True)
    labels = {}
    for number, note in enumerate(batch, start=1):
        item = items.get(number)
        if number not in items:
            labels[note.digest] = Label(OUTCOME_FAILURE, cause=CAUSE_MISSING)
        elif item is None or not item_is_well_formed(item):
            labels[note.digest] = Label(OUTCOME_FAILURE, cause=CAUSE_UNPARSEABLE)
        else:
            labels[note.digest] = judge_item(note.note, item, catalogue.ids)
    return BatchLabels(labels, answered=True)


def run_batches(
    pin: CodexModelPin,
    catalogue: Catalogue,
    batches: list[list[Note]],
    *,
    purpose: str,
    on_done: Callable[[list[Note], BatchLabels], None],
) -> None:
    """Send *batches*, up to ``PARALLEL_CALLS`` calls at a time; ``on_done`` runs on this thread for each.

    Worker threads only call the model, all through one client. Each call puts
    its future on a queue when it ends, and this thread takes them from there,
    so it never holds a future's lock while it waits. An interrupt aborts that
    client: a call that has not started connecting, or is still connecting,
    does not send its request; a request being written at that instant can
    still go out; a call waiting for its answer ends. It starts no queued call
    and waits for none that is running. The answers of calls that had already finished
    still go to ``on_done``, each once, so their labels reach the cache.
    """
    client = api_client_for(pin)
    pending = iter(batches)
    running: dict[Future[ModelCallResult], list[Note]] = {}
    finished: SimpleQueue[Future[ModelCallResult]] = SimpleQueue()
    executor = ThreadPoolExecutor(max_workers=PARALLEL_CALLS)

    def submit_next() -> None:
        batch = next(pending, None)
        if batch is not None:
            future = executor.submit(call_batch, client, pin, catalogue, batch, purpose)
            running[future] = batch
            future.add_done_callback(finished.put)

    try:
        for _ in range(PARALLEL_CALLS):
            submit_next()
        while running:
            future = finished.get()
            batch = running.pop(future)
            on_done(batch, judge_batch(catalogue, batch, future.result()))
            submit_next()
    except BaseException:
        # A future leaves ``running`` only when it is handed to ``on_done``, so each finished one left is handed once.
        done = [(future, batch) for future, batch in running.items() if future.done()]
        client.abort()
        executor.shutdown(wait=False, cancel_futures=True)
        for future, batch in done:
            result = None if future.cancelled() or future.exception() is not None else future.result()
            if result is not None and result.status is ModelCallStatus.ANSWERED:
                on_done(batch, judge_batch(catalogue, batch, result))
        raise
    executor.shutdown(wait=True)


@dataclass
class LabelCache:
    """Non-failure labels by note digest, catalogue version, prompt version and model pin, in one JSONL file."""

    path: Path
    entries: dict[tuple[str, str, str, str], Label] = field(default_factory=dict)

    @staticmethod
    def key(digest: str, catalogue_version: str, prompt_version: str, pin: dict[str, str]) -> tuple[str, str, str, str]:
        return digest, catalogue_version, prompt_version, _canonical(pin)

    @classmethod
    def read(cls, path: Path) -> LabelCache:
        cache = cls(path)
        if not path.is_file():
            return cache
        for line in jsonl_records(path.read_text(encoding="utf-8")):
            try:
                record = json.loads(line)
                key = cls.key(
                    record["note_digest"], record["catalogue_version"], record["prompt_version"], record["model_pin"]
                )
                label = Label.from_record(record["label"])
            except (ValueError, KeyError, TypeError):
                continue
            if label.outcome != OUTCOME_FAILURE:
                cache.entries[key] = label
        return cache

    def get(self, key: tuple[str, str, str, str]) -> Label | None:
        return self.entries.get(key)

    def append(self, records: list[tuple[tuple[str, str, str, str], Label]]) -> None:
        kept = [(key, label) for key, label in records if label.outcome != OUTCOME_FAILURE]
        if not kept:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # It holds her words: a new cache file is readable by the owner only; an existing one keeps its mode.
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
            for key, label in kept:
                record = {
                    "note_digest": key[0],
                    "catalogue_version": key[1],
                    "prompt_version": key[2],
                    "model_pin": json.loads(key[3]),
                    "label": label.as_record(),
                }
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                self.entries[key] = label
            handle.flush()
            os.fsync(handle.fileno())


@dataclass
class SortRun:
    """What one sort run did: labels by digest and the call budget it used."""

    labels: dict[str, Label] = field(default_factory=dict)
    reused: int = 0
    labelled: int = 0
    retried: int = 0
    calls: int = 0
    ceiling_reached: bool = False

    def batches_within_ceiling(self, notes: list[Note]) -> tuple[list[list[Note]], list[Note]]:
        """*notes* in batches the remaining calls can send, and the notes beyond the ceiling."""
        batches = [notes[start : start + BATCH_SIZE] for start in range(0, len(notes), BATCH_SIZE)]
        allowed = max(0, MAX_CALLS_PER_RUN - self.calls)
        if len(batches) > allowed:
            self.ceiling_reached = True
        return batches[:allowed], [note for batch in batches[allowed:] for note in batch]


def _distinct(notes: Iterable[Note]) -> list[Note]:
    by_digest: dict[str, Note] = {}
    for note in notes:
        by_digest.setdefault(note.digest, note)
    return [by_digest[digest] for digest in sorted(by_digest)]


def sort_notes(pin: CodexModelPin, catalogue: Catalogue, notes: Iterable[Note], cache: LabelCache) -> SortRun:
    """Label every distinct note not cached under the current key, in fixed batches, up to the call ceiling.

    Notes that failed in a call the model answered are sent once more in the
    same run; notes of a call that failed as a whole are not.
    """
    run = SortRun()
    pin_key = pin_record(pin)
    prompt_version = sort_prompt_version()
    pending: list[Note] = []
    for note in _distinct(notes):
        cached = cache.get(LabelCache.key(note.digest, catalogue.version, prompt_version, pin_key))
        if cached is None:
            pending.append(note)
        else:
            run.labels[note.digest] = cached
            run.reused += 1
    retry: list[Note] = []

    def done(batch: list[Note], result: BatchLabels) -> None:
        run.calls += 1
        run.labels.update(result.labels)
        run.labelled += sum(1 for label in result.labels.values() if label.outcome != OUTCOME_FAILURE)
        if result.answered:
            retry.extend(note for note in batch if result.labels[note.digest].outcome == OUTCOME_FAILURE)
        cache.append(
            [
                (LabelCache.key(digest, catalogue.version, prompt_version, pin_key), label)
                for digest, label in result.labels.items()
            ]
        )

    batches, beyond = run.batches_within_ceiling(pending)
    for note in beyond:
        run.labels[note.digest] = Label(OUTCOME_FAILURE, cause=CAUSE_CEILING)
    run_batches(pin, catalogue, batches, purpose=PURPOSE_SORT, on_done=done)
    # The retry pass: in note-digest order, whatever order the first calls finished in.
    second = sorted(retry, key=lambda note: note.digest)
    retry.clear()
    batches, _beyond = run.batches_within_ceiling(second)
    run.retried = sum(len(batch) for batch in batches)
    run_batches(pin, catalogue, batches, purpose=PURPOSE_SORT, on_done=done)
    return run


def recheck(
    pin: CodexModelPin,
    catalogue: Catalogue,
    notes: Iterable[Note],
    run: SortRun,
    sample_size: int,
    seed: int,
) -> dict[str, Any]:
    """Label a seeded sample of labelled notes again without the cache; compare, never replace."""
    labelled = [note for note in _distinct(notes) if run.labels[note.digest].outcome != OUTCOME_FAILURE]
    sample = random.Random(seed).sample(labelled, min(sample_size, len(labelled)))
    figures: dict[str, Any] = {"requested": sample_size, "seed": seed, "sampled": len(sample)}
    counts = {"compared": 0, "agreed": 0, "failed": 0}

    def done(batch: list[Note], result: BatchLabels) -> None:
        run.calls += 1
        for note in batch:
            label, first = result.labels[note.digest], run.labels[note.digest]
            if label.outcome == OUTCOME_FAILURE:
                counts["failed"] += 1
                continue
            counts["compared"] += 1
            counts["agreed"] += label.outcome == first.outcome and label.reason_ids == first.reason_ids

    batches, beyond = run.batches_within_ceiling(sample)
    run_batches(pin, catalogue, batches, purpose=PURPOSE_RECHECK, on_done=done)
    compared = counts["compared"]
    figures.update(
        compared=compared,
        agreed=counts["agreed"],
        agreement=round(counts["agreed"] / compared, 4) if compared else None,
        failed=counts["failed"],
        not_run=len(beyond),
    )
    return figures


# -- Writing -------------------------------------------------------------------


def _temporary_beside(path: Path, text: str) -> Path:
    """A new temporary file with *text*, unique to this call, in *path*'s directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return Path(name)


def _write_atomically(path: Path, text: str) -> None:
    temporary = _temporary_beside(path, text)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def note_label_records(notes: Iterable[Note], labels: dict[str, Label]) -> list[dict[str, Any]]:
    """One Note Label per taken note, keyed by Candidate ID and decision date."""
    records = []
    for note in sorted(notes, key=lambda item: (item.candidate_id, item.decision_date or "")):
        label = labels[note.digest]
        records.append(
            {
                "candidate_id": note.candidate_id,
                "decision_date": note.decision_date,
                "period": note.period,
                "editor_status": note.editor_status,
                "note": note.note,
                "note_digest": note.digest,
                **label.as_record(),
            }
        )
    return records


def write_sort_output(corpus: Corpus, records: list[dict[str, Any]], run_info: dict[str, Any]) -> Path:
    """Write the labels, then the run record that names their digest, then the report."""
    output = corpus.directory / OUTPUT_DIR_NAME
    report = build_report(records, run_info)
    labels_text = "".join(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n" for record in records)
    run_info = {**run_info, LABELS_DIGEST_KEY: _digest(labels_text)}
    _write_atomically(output / LABELS_FILE, labels_text)
    _write_atomically(output / RUN_FILE, json.dumps(run_info, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    _write_atomically(output / REPORT_JSON, json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    _write_atomically(output / REPORT_MD, render_report(report))
    return output


def _print_spend(calls: int, totals: dict[str, int | float]) -> None:
    print(f"calls_made={calls}")
    print(f"call_ceiling={MAX_CALLS_PER_RUN}")
    for name in sorted(totals):
        print(f"spend_{name}={totals[name]}")


def _corpus_version(corpus: Corpus) -> dict[str, Any]:
    return {
        "directory": corpus.directory.name,
        "source_commit": corpus.manifest.get("source_commit"),
        "records_sha256": corpus.manifest.get("records_sha256"),
    }


# -- Actions -------------------------------------------------------------------


def run_sort(corpus_dir: Path | None, catalogue_path: Path, recheck_size: int, seed: int) -> int:
    corpus = load_corpus(resolve_corpus_dir(corpus_dir))
    catalogue = load_catalogue(catalogue_path, corpus.all_note_texts)
    pin = load_pin()
    cache = LabelCache.read(corpus.directory.parent / CACHE_DIR_NAME / CACHE_FILE)
    with recording_model_usage() as ledger:
        run = sort_notes(pin, catalogue, corpus.notes, cache)
        recheck_figures = None
        if recheck_size > 0 and not run.ceiling_reached:
            recheck_figures = recheck(pin, catalogue, corpus.notes, run, recheck_size, seed)
        totals = ledger.totals()
    records = note_label_records(corpus.notes, run.labels)
    failures = sum(1 for record in records if record["outcome"] == OUTCOME_FAILURE)
    recheck_failed = recheck_figures["failed"] if recheck_figures is not None else 0
    run_info = {
        "corpus": _corpus_version(corpus),
        "catalogue": {"version": catalogue.version, "reasons": [dict(reason) for reason in catalogue.reasons]},
        "prompt_version": sort_prompt_version(),
        "model_pin": pin_record(pin),
        "held_out_from": HELD_OUT_FROM,
        "not_labelled": corpus.not_labelled,
        "cache": {
            "distinct_notes": len(run.labels),
            "reused": run.reused,
            "labelled_this_run": run.labelled,
            "retried": run.retried,
            "calls_made": run.calls,
            "call_ceiling": MAX_CALLS_PER_RUN,
            "batch_size": BATCH_SIZE,
            "ceiling_reached": run.ceiling_reached,
        },
        "spend": totals,
        "recheck": recheck_figures,
    }
    output = write_sort_output(corpus, records, run_info)
    print(f"labels_file={output / LABELS_FILE}")
    print(f"report_file={output / REPORT_MD}")
    print(f"notes_labelled={len(records)}")
    print(f"not_labelled={corpus.not_labelled}")
    print(f"reused={run.reused}")
    print(f"labelled_this_run={run.labelled}")
    print(f"retried={run.retried}")
    print(f"failures={failures}")
    if recheck_figures is not None:
        print(f"recheck_compared={recheck_figures['compared']}")
        print(f"recheck_agreement={recheck_figures['agreement']}")
        print(f"recheck_failed={recheck_failed}")
    _print_spend(run.calls, totals)
    if run.ceiling_reached:
        print("result=call_ceiling_reached: the labels made so far are kept; run sort again for the rest")
        return EXIT_CEILING
    if failures:
        print("result=done_with_failures: run sort again to retry the failed notes")
        return EXIT_FAILURES
    if recheck_failed:
        print("result=recheck_failed: the labels are kept; run sort --recheck again for a full recheck")
        return EXIT_FAILURES
    return EXIT_DONE


def draft_input(corpus: Corpus) -> list[dict[str, str]]:
    """The development-period notes, distinct, with their editor status and nothing else."""
    notes = _distinct(note for note in corpus.notes if note.period == PERIOD_DEVELOPMENT)
    return [{"editor_status": note.editor_status, "note": note.note} for note in notes]


def draft_reasons(answer: list[Any], note_texts: Iterable[str]) -> tuple[list[dict[str, str]], list[str]]:
    """The valid reasons of a draft answer, and one line per dropped reason saying which and why.

    Each reason is judged on its own, so one malformed reason costs only itself.
    A repeated id keeps the first valid reason with it.
    """
    texts = list(note_texts)
    kept: list[dict[str, str]] = []
    dropped: list[str] = []
    seen: set[str] = set()
    for index, reason in enumerate(answer):
        reason_id = reason.get("id") if isinstance(reason, dict) else None
        name = reason_id if isinstance(reason_id, str) and _REASON_ID.match(reason_id) else f"reasons[{index}]"
        problems = [problem.replace("reasons[0]", "the reason", 1) for problem in reason_problems([reason])]
        if problems:
            dropped.append(f"{name}: {'; '.join(problems)}")
        elif reason["id"] in seen:
            dropped.append(f"{name}: it repeats the id of an earlier reason")
        elif leaked_note_fields(reason, texts):
            dropped.append(f"{name}: it holds a whole note verbatim")
        else:
            seen.add(reason["id"])
            kept.append({field_name: reason[field_name] for field_name in REASON_FIELDS})
    return kept, dropped


def run_draft(corpus_dir: Path | None, catalogue_path: Path) -> int:
    draft_path = draft_path_for(catalogue_path)
    check_draft_path(draft_path)
    corpus = load_corpus(resolve_corpus_dir(corpus_dir))
    if draft_path.exists():
        raise ReasonCatalogueRefusal("draft_exists", f"{draft_path.name} exists; the command never overwrites a draft")
    items = draft_input(corpus)
    size = sum(len(item["note"]) for item in items)
    if size > DRAFT_INPUT_MAX_CHARS:
        raise ReasonCatalogueRefusal(
            "draft_input_too_large", f"the development notes hold {size} characters, above {DRAFT_INPUT_MAX_CHARS}"
        )
    if not items:
        raise ReasonCatalogueRefusal("no_corpus", "the corpus holds no development-period note to draft from")
    pin = load_pin()
    with recording_model_usage() as ledger:
        result = call_model(
            api_client_for(pin),
            pin,
            DRAFT_PROMPT,
            {"notes.json": {"notes": items}},
            DRAFT_SCHEMA,
            purpose=PURPOSE_DRAFT,
            max_output_tokens=DRAFT_MAX_OUTPUT,
        )
        totals = ledger.totals()
    if result.status is not ModelCallStatus.ANSWERED:
        print(f"result=draft_failed: {failure_cause(result)}; nothing was written")
        _print_spend(1, totals)
        return EXIT_FAILURES
    answer = result.payload.get("reasons") if isinstance(result.payload, dict) else None
    if not isinstance(answer, list):
        print("result=draft_unusable: the answer holds no list of reasons; nothing was written")
        _print_spend(1, totals)
        return EXIT_FAILURES
    kept, dropped = draft_reasons(answer, corpus.all_note_texts)
    for line in dropped:
        print(f"dropped_reason={line}")
    if not kept:
        print("result=draft_unusable: no proposed reason is a valid catalogue reason; nothing was written")
        _print_spend(1, totals)
        return EXIT_FAILURES
    document = {
        "format_version": CATALOGUE_FORMAT_VERSION,
        "draft": {
            "corpus_source_commit": corpus.manifest.get("source_commit"),
            "prompt_version": draft_prompt_version(),
            "model_pin": pin_record(pin),
            "notes_read": len(items),
        },
        "reasons": kept,
    }
    # The draft passes the same validation sort applies to a catalogue.
    parse_catalogue(document, corpus.all_note_texts)
    _write_new(draft_path, json.dumps(document, ensure_ascii=False, indent=2) + "\n")
    print(f"draft_file={draft_path}")
    print(f"reasons_proposed={len(kept)}")
    print(f"notes_read={len(items)}")
    _print_spend(1, totals)
    print(
        "next=edit the draft, then save it as the catalogue; "
        f"or run sort --catalogue {draft_path} to see it against the notes"
    )
    return EXIT_DONE


def _write_new(path: Path, text: str) -> None:
    """Write *path* only if it does not exist yet: nothing is ever overwritten."""
    temporary = _temporary_beside(path, text)
    try:
        os.link(temporary, path)
    except FileExistsError as exc:
        raise ReasonCatalogueRefusal(
            "draft_exists", f"{path.name} exists; the command never overwrites a draft"
        ) from exc
    finally:
        temporary.unlink(missing_ok=True)


def run_report(corpus_dir: Path | None, as_json: bool) -> int:
    directory = resolve_corpus_dir(corpus_dir)
    output = directory / OUTPUT_DIR_NAME
    try:
        data = (output / LABELS_FILE).read_bytes()
        records = [json.loads(line) for line in jsonl_records(data.decode("utf-8"))]
        run_info = json.loads((output / RUN_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReasonCatalogueRefusal("no_labels", "no Note Labels beside this corpus; run sort first") from exc
    if not isinstance(run_info, dict) or run_info.get(LABELS_DIGEST_KEY) != hashlib.sha256(data).hexdigest():
        raise ReasonCatalogueRefusal(
            "labels_incomplete",
            "the Note Labels do not match the run record of the last sort, which may have stopped midway; "
            "run sort again",
        )
    report = build_report(records, run_info)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_report(report), end="")
    return EXIT_DONE


def reason_catalogue_command(
    action: str,
    *,
    corpus_dir: Path | None,
    catalogue: Path | None,
    recheck_size: int = 0,
    seed: int = 0,
    as_json: bool = False,
) -> int:
    """CLI delegate: 0 done, 2 refused, 3 done with failures to retry, 4 call ceiling reached."""
    catalogue_path = catalogue if catalogue is not None else repository_root() / DEFAULT_CATALOGUE
    try:
        if action == "draft":
            return run_draft(corpus_dir, catalogue_path)
        if action == "sort":
            if recheck_size < 0:
                raise ReasonCatalogueRefusal("invalid_argument", "--recheck must be zero or more")
            largest = MAX_CALLS_PER_RUN * BATCH_SIZE
            if recheck_size > largest:
                raise ReasonCatalogueRefusal(
                    "invalid_argument",
                    f"--recheck {recheck_size} needs more than one run's {MAX_CALLS_PER_RUN} calls of "
                    f"{BATCH_SIZE} notes; the largest sample one run allows is {largest}",
                )
            return run_sort(corpus_dir, catalogue_path, recheck_size, seed)
        return run_report(corpus_dir, as_json)
    except ReasonCatalogueRefusal as refusal:
        print(f"reason_code={refusal.code}")
        print(f"error={refusal.message}")
        return EXIT_REFUSED

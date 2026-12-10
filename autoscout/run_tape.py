"""The Run Tape: what one start of a night received from outside the process (Issue #1362).

A weekly run whose config sets ``"run_tape": {"record": true}`` records every
model call it makes, with its answer, and the saved result of each pass that is
not traffic of the run process (#1367, :mod:`autoscout.saved_results`), so
that a later Night Replay (#1363) can run the same night offline. This module alone knows how a tape is laid out on
disk. Everything else uses its interface:

- :func:`open_tape_for_writing` makes a new tape directory and returns a
  :class:`TapeWriter`, which saves an answer under its question
  (:meth:`TapeWriter.save`) and finishes the tape, complete or not, with its
  manifest (:meth:`TapeWriter.finish`).
- :func:`open_tape` reads a tape back as a :class:`TapeReader`, whose
  :meth:`TapeReader.next_answer` takes the next answer recorded for a
  question. An answer is found by its question (:func:`question_key`), not by
  its position; a question asked more than once gets its answers in the order
  they were recorded.
- :class:`RunTapeRecorder` is what a weekly run opens: it creates the tape on
  the first thing it has to record, follows the stage the run is in, and never
  raises. A failure of its own leaves the night untaped or the tape
  incomplete, and is reported as a :class:`RunTapeProblem` the workflow logs
  under :data:`RUN_TAPE_STAGE`.
- :func:`list_taped_nights` lists the taped nights under a tape directory
  (#1370): per night its starts, and per start which kind it is, whether its
  tape is complete and whether it produced the published result.
- :func:`prune_taped_nights` removes the oldest nights until the tapes are
  within the weekly config's :class:`RetentionLimits` (#1370); a weekly run
  calls it through :meth:`RunTapeRecorder.prune` before its commit.
- The web tape (#1364): the HTTP traffic of the run, one VCR.py cassette per
  stage, in the tape directory's ``web/`` (:mod:`autoscout.web_tape` writes
  and reads it). The recorder counts its requests per stage beside the model
  calls, and the config's :class:`TapeSelection` says which stages are taped.
  A stage is the one the run is in, or the one bound to the thread that asks
  (:func:`in_stage`): the Kirkus pass runs on a thread of its own beside
  capture.

A tape is machine-local. It lives under :data:`TAPE_DIRECTORY`, which Git
ignores, one directory per start of a night, and the workflow never commits
or sends it. A night is all its starts: retention counts nights by the
night's date and keeps or removes a night's starts together.

Layout (version :data:`TAPE_FORMAT_VERSION`): ``manifest.json``, replaced
atomically, and ``tape.jsonl.gz``, one gzip stream of JSON lines flushed after
every record. A long string (a prompt, an answer) is stored once as a blob
line and referred to by its digest, so a retried question or a follow-up that
repeats the first request costs no second copy. A start that dies leaves a
stream without its gzip trailer and a manifest that says ``complete: false``;
:func:`open_tape` reads every record before the break and reports the tape as
incomplete.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import zlib
from collections import deque
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import Any

from autoscout import elapsed_time
from autoscout.tape_secrets import CREDENTIALS_FIELD
from autoscout.tape_secrets import Scrubber
from autoscout.tape_secrets import encoded_bytes
from autoscout.tape_secrets import held_names
from autoscout.tape_secrets import leaves
from autoscout.tape_secrets import readable_bytes
from autoscout.tape_secrets import scan_manifest
from autoscout.tape_secrets import scan_tape
from autoscout.virtual_time import CHECKPOINTS_FIELD
from autoscout.virtual_time import checkpoint_label

# 2 (#1365): a request or a model call that raised is on the tape as its failure; code of version 1 would misread it.
# 3 (#1366): a tape keeps no credential and its questions are cleaned; a replay looks them up cleaned, so a tape of
# version 2 could miss its own answers, and it may hold a credential.
TAPE_FORMAT_VERSION = 3

# Relative to the repository root; ignored by Git (.gitignore).
TAPE_DIRECTORY = Path("data") / "run-tapes"

# The weekly config's switch: an object, so later tickets add fields beside
# ``record`` (#1364 the taped stages).
RUN_TAPE_CONFIG_KEY = "run_tape"
RECORD_FIELD = "record"
# The retention limits (#1370): how many nights of tapes to keep, and how much
# disk all of them may take, in gigabytes of 10**9 bytes.
KEEP_NIGHTS_FIELD = "keep_nights"
KEEP_GIGABYTES_FIELD = "keep_gigabytes"
_CONFIG_FIELDS = (RECORD_FIELD, KEEP_NIGHTS_FIELD, KEEP_GIGABYTES_FIELD)
DEFAULT_KEEP_NIGHTS = 60
# A first guess, to be tuned once #1371 measures a real night's tape.
DEFAULT_KEEP_GIGABYTES = 20
BYTES_PER_GIGABYTE = 1_000_000_000

# The workflow log stage under which a recorder problem is logged.
RUN_TAPE_STAGE = "run-tape"

# The kinds of question a tape holds.
MODEL_CALL = "model"
# What a pass that is not traffic of the run process gave the night (#1367), asked by the pass's name.
SAVED_RESULT = "saved_result"
WEB_REQUEST = "web"
# The kinds the config can tape per stage; a saved result is kept whenever a tape is.
TAPE_KINDS = (MODEL_CALL, WEB_REQUEST)
# The directory of a tape that holds its web tape (#1364).
WEB_DIRECTORY = "web"

# The environment variables that decide which questions a night asks (#1364):
# the replay sets them as the night had them. The grounded discovery
# endpoint decides whether description enrichment asks anything, and where.
REPLAY_ENVIRONMENT = ("AUTOSCOUT_GROUNDED_DISCOVERY_ENDPOINT",)

# Which start of the night a tape belongs to.
START_FIRST = "first"
START_SECOND_ATTEMPT = "second_attempt"
START_RESTART_ON_UPDATED_CODE = "restart_on_updated_code"

# Why a night is untaped or its tape incomplete; each is logged once per start.
REASON_CONFIG_INVALID = "run_tape_config_invalid"
REASON_DIRECTORY_UNWRITABLE = "run_tape_directory_unwritable"
REASON_RECORD_NOT_SERIALISABLE = "run_tape_record_not_serialisable"
REASON_RECORD_WRITE_FAILED = "run_tape_record_write_failed"
REASON_MANIFEST_WRITE_FAILED = "run_tape_manifest_write_failed"
REASON_CALL_NOT_RECORDED = "run_tape_call_not_recorded"
REASON_RESULT_NOT_SAVED = "run_tape_result_not_saved"
REASON_RECORDER_FAILED = "run_tape_recorder_failed"
# The web tape's own (#1364): VCR.py, the tape extra, is not installed; a web
# request could not be recorded whole.
REASON_WEB_LIBRARY_MISSING = "run_tape_web_library_missing"
REASON_WEB_REQUEST_NOT_RECORDED = "run_tape_web_request_not_recorded"

# Why the retention of tapes did not go as configured (#1370); none stops or changes a night.
REASON_RETENTION_INVALID = "run_tape_retention_invalid"
REASON_PRUNE_LIST_FAILED = "run_tape_prune_list_failed"
REASON_PRUNE_REMOVE_FAILED = "run_tape_prune_remove_failed"

# What the scan after the run found (#1366): something on the tape that must
# not be stored, the scan could not read the tape, or the tape could not be
# deleted. None stops or changes a night; the first two delete the start's tape.
REASON_SCAN_FINDING = "run_tape_scan_finding"
REASON_SCAN_FAILED = "run_tape_scan_failed"
REASON_DELETE_FAILED = "run_tape_delete_failed"

# How a problem leaves the tape.
STATUS_UNTAPED = "untaped"
STATUS_INCOMPLETE = "incomplete"
# The retention's entries in the workflow log: the limits fell back to their
# defaults, older nights were removed, or the pruning failed (#1370).
STATUS_DEFAULT_LIMITS = "default_limits"
STATUS_PRUNED = "pruned"
STATUS_PRUNE_FAILED = "prune_failed"
# The scan's entries (#1366): the start's tape was deleted, or could not be.
STATUS_DELETED = "deleted"
STATUS_DELETE_FAILED = "delete_failed"

# Why a tape is refused for reading.
REFUSED_MANIFEST_UNREADABLE = "run_tape_manifest_unreadable"
REFUSED_FORMAT_VERSION = "run_tape_format_version_unsupported"
REFUSED_STREAM_UNREADABLE = "run_tape_stream_unreadable"

MANIFEST_FILE = "manifest.json"
STREAM_FILE = "tape.jsonl.gz"

# A string at least this long is stored once, as a blob.
_BLOB_MIN_CHARS = 256
_BLOB = "$blob"
# Marks a dict of the recorded data that itself has the shape of a blob reference.
_LITERAL = "$literal"
_GIT_TIMEOUT_SECONDS = 10.0


class TapeWriteError(Exception):
    """A tape could not be written; ``reason_code`` is one of the ``REASON_*`` constants."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class TapeRefused(Exception):
    """A tape that cannot be read; ``reason_code`` is one of the ``REFUSED_*`` constants."""

    def __init__(self, reason_code: str, detail: str = "") -> None:
        super().__init__(f"{reason_code}: {detail}" if detail else reason_code)
        self.reason_code = reason_code


# -- The question ------------------------------------------------------------------


def question_key(kind: str, question: Mapping[str, Any]) -> str:
    """The key an answer is found by: a digest of the kind and the whole question.

    A question's ``local`` parts (where the call ran: its working directory and
    response file) are left out at every depth, because they name this
    machine's temporary directories rather than what was asked; a follow-up
    call carries the question it follows, with that call's own ``local`` part
    (#1363). A replay that needs to normalise more changes this function, not
    the stored format.
    """
    canonical = json.dumps([kind, _asked(question)], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def saved_result_question(name: str) -> dict[str, str]:
    """The question a saved result is found by: the name of the pass that gave it (#1367)."""
    return {"pass": str(name)}


def _asked(value: Any) -> Any:
    """*value* without the ``local`` part of any object in it."""
    if isinstance(value, Mapping):
        return {name: _asked(item) for name, item in value.items() if name != "local"}
    if isinstance(value, list | tuple):
        return [_asked(item) for item in value]
    return value


# -- Writing -------------------------------------------------------------------------


class TapeWriter:
    """One tape being written. Thread-safe; every failure raises :class:`TapeWriteError`.

    Each record is written whole under one lock and flushed before
    :meth:`save` returns, so records from several threads never interleave and
    a start that dies keeps every record saved before it.

    Nothing is written that *scrubber* has not cleaned (#1366): a question and
    the manifest of the known credentials and of credential shapes, an answer
    of the known credentials.
    """

    def __init__(self, directory: Path, manifest: Mapping[str, Any], scrubber: Scrubber | None = None) -> None:
        self.directory = directory
        self.scrubber = scrubber if scrubber is not None else Scrubber()
        self._lock = threading.Lock()
        self._fields: dict[str, Any] = dict(manifest)
        self._blobs: set[str] = set()
        self._calls = 0
        self._counts: dict[str, dict[str, int]] = {}
        # What is kept on the tape and is not a question (#1422: the Web Door's refusals), for the scan.
        self._kept_otherwise = 0
        self._broken = False
        self._finished = False
        try:
            self._raw = (directory / STREAM_FILE).open("wb")
            self._stream = gzip.GzipFile(fileobj=self._raw, mode="wb", mtime=0)
        except OSError as exc:
            raise TapeWriteError(REASON_DIRECTORY_UNWRITABLE) from exc

    def save(
        self,
        kind: str,
        question: Mapping[str, Any],
        answer: Mapping[str, Any],
        *,
        stage: str,
        purpose: str,
        sent_at: datetime,
        seconds: float,
    ) -> None:
        """Save *answer* under *question*, with the stage it was asked in and its timing."""
        with self._lock:
            if self._broken or self._finished:
                raise TapeWriteError(REASON_RECORD_WRITE_FAILED)
            new_blobs: dict[str, str] = {}
            try:
                record = {
                    "type": "call",
                    "sequence": self._calls + 1,
                    "kind": kind,
                    "stage": stage,
                    "purpose": purpose,
                    "sent_at": sent_at.astimezone(UTC).isoformat(),
                    "seconds": round(float(seconds), 6),
                    "question": _stored(self.scrubber.question(question), self._blobs, new_blobs),
                    "answer": _stored(self.scrubber.answer(answer), self._blobs, new_blobs),
                }
                lines = [_line({"type": "blob", "digest": digest, "text": text}) for digest, text in new_blobs.items()]
                lines.append(_line(record))
            except (TypeError, ValueError) as exc:
                raise TapeWriteError(REASON_RECORD_NOT_SERIALISABLE) from exc
            try:
                self._stream.write(b"".join(lines))
                self._stream.flush()
                self._raw.flush()
            except (OSError, ValueError) as exc:
                self._broken = True
                raise TapeWriteError(REASON_RECORD_WRITE_FAILED) from exc
            self._blobs.update(new_blobs)
            self._calls += 1
            stage_counts = self._counts.setdefault(stage, {})
            stage_counts[kind] = stage_counts.get(kind, 0) + 1

    @property
    def recorded(self) -> int:
        """How much was recorded: the questions counted, the stream's and those kept outside it, and the rest kept.

        A scan after a clean one reads the whole tape again once this changed.
        """
        with self._lock:
            return sum(sum(counts.values()) for counts in self._counts.values()) + self._kept_otherwise

    def abandon(self) -> None:
        """Stop writing at once, the stream closed and no manifest written: the tape is being deleted (#1366)."""
        with self._lock:
            self._finished = True
            for handle in (self._stream, self._raw):
                try:
                    handle.close()
                except (OSError, ValueError):
                    pass

    def count(self, kind: str, stage: str) -> None:
        """Count one question of *kind* asked in *stage* that is kept outside the stream (#1364: the web tape)."""
        with self._lock:
            stage_counts = self._counts.setdefault(stage, {})
            stage_counts[kind] = stage_counts.get(kind, 0) + 1

    def kept(self) -> None:
        """Count one thing kept on the tape that is not a question (a door refusal, #1422), so the scan reads it."""
        with self._lock:
            self._kept_otherwise += 1

    def checkpoint(self, **fields: Any) -> None:
        """Write the manifest as it stands, still incomplete, with *fields* added."""
        with self._lock:
            self._fields.update(fields)
            self._write_manifest(complete=False)

    def finish(self, *, complete: bool, **fields: Any) -> None:
        """Close the stream and write the final manifest; ``complete`` only when nothing was lost."""
        with self._lock:
            if self._finished:
                return
            self._finished = True
            self._fields.update(fields)
            failure: str | None = REASON_RECORD_WRITE_FAILED if self._broken else None
            try:
                self._stream.close()
                self._raw.close()
            except (OSError, ValueError):
                failure = failure or REASON_RECORD_WRITE_FAILED
            self._write_manifest(complete=complete and failure is None)
        if failure is not None:
            raise TapeWriteError(failure)

    def _write_manifest(self, *, complete: bool) -> None:
        manifest = {
            **self.scrubber.question(self._fields),
            "format_version": TAPE_FORMAT_VERSION,
            "calls": self._calls,
            "stage_counts": {stage: dict(counts) for stage, counts in self._counts.items()},
            "complete": complete,
        }
        path = self.directory / MANIFEST_FILE
        temporary = path.with_name(f".{MANIFEST_FILE}.tmp")
        try:
            data = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
            with temporary.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except (OSError, TypeError, ValueError) as exc:
            raise TapeWriteError(REASON_MANIFEST_WRITE_FAILED) from exc


def open_tape_for_writing(
    shelf: Path, name: str, manifest: Mapping[str, Any], scrubber: Scrubber | None = None
) -> TapeWriter:
    """Make a new directory *name* under *shelf* and start a tape in it, cleaned by *scrubber*.

    Two starts never share a directory: a name already taken gets a numbered
    suffix. The manifest is written at once, incomplete, so even a start that
    dies before its first record leaves a tape that reads as incomplete.
    """
    try:
        shelf.mkdir(parents=True, exist_ok=True)
        directory = _new_directory(shelf, name)
    except OSError as exc:
        raise TapeWriteError(REASON_DIRECTORY_UNWRITABLE) from exc
    writer = TapeWriter(directory, manifest, scrubber)
    writer.checkpoint()
    return writer


def _new_directory(shelf: Path, name: str) -> Path:
    for attempt in range(1, 1000):
        directory = shelf / (name if attempt == 1 else f"{name}-{attempt}")
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        return directory
    raise FileExistsError(name)


def _line(record: Mapping[str, Any]) -> bytes:
    return (json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def _stored(value: Any, known: set[str], new: dict[str, str]) -> Any:
    """*value* with each long string replaced by a reference to its blob, collected in *new*."""
    if isinstance(value, str):
        if len(value) < _BLOB_MIN_CHARS:
            return value
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
        if digest not in known:
            new[digest] = value
        return {_BLOB: digest}
    if isinstance(value, Mapping):
        stored = {}
        for name, item in value.items():
            if not isinstance(name, str):
                raise TypeError("a recorded object has a key that is not a string")
            stored[name] = _stored(item, known, new)
        if stored and set(stored) <= {_BLOB, _LITERAL}:
            return {_LITERAL: stored}
        return stored
    if isinstance(value, list | tuple):
        return [_stored(item, known, new) for item in value]
    if value is None or isinstance(value, bool | int | float):
        return value
    raise TypeError(f"a recorded value of type {type(value).__name__} cannot be stored")


def _restored(value: Any, blobs: Mapping[str, str]) -> Any:
    if isinstance(value, dict):
        if set(value) == {_BLOB}:
            return blobs[value[_BLOB]]
        if set(value) == {_LITERAL}:
            return {name: _restored(item, blobs) for name, item in value[_LITERAL].items()}
        return {name: _restored(item, blobs) for name, item in value.items()}
    if isinstance(value, list):
        return [_restored(item, blobs) for item in value]
    return value


# -- Reading -------------------------------------------------------------------------


@dataclass(frozen=True)
class TapedCall:
    """One recorded question and its answer, with when it was asked and how long the answer took."""

    sequence: int
    kind: str
    stage: str
    purpose: str
    sent_at: datetime
    seconds: float
    question: dict[str, Any]
    answer: dict[str, Any]


class TapeReader:
    """A tape read back. ``complete`` is false for a tape whose start did not finish it.

    A question is looked up as the tape stored it: cleaned of credentials by
    ``scrubber``, with the placeholders a replay gives for the night's (#1366).
    """

    def __init__(self, directory: Path, manifest: dict[str, Any], calls: list[TapedCall], intact: bool) -> None:
        self.directory = directory
        self.manifest = manifest
        self.scrubber = Scrubber.for_replay(manifest)
        self.calls: tuple[TapedCall, ...] = tuple(calls)
        self.complete = bool(manifest.get("complete") is True and intact and manifest.get("calls") == len(calls))
        self._queues: dict[tuple[str, str], deque[TapedCall]] = {}
        for call in calls:
            self._queues.setdefault((call.kind, question_key(call.kind, call.question)), deque()).append(call)

    def next_answer(self, kind: str, question: Mapping[str, Any]) -> TapedCall | None:
        """The next recorded call for *question*, in the order recorded; ``None`` when none is left."""
        queue = self._queues.get((kind, question_key(kind, self.scrubber.question(question))))
        return queue.popleft() if queue else None


def open_tape(directory: Path) -> TapeReader:
    """Read the tape in *directory*, or raise :class:`TapeRefused` with a named reason."""
    try:
        manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TapeRefused(REFUSED_MANIFEST_UNREADABLE, type(exc).__name__) from exc
    if not isinstance(manifest, dict):
        raise TapeRefused(REFUSED_MANIFEST_UNREADABLE, "not an object")
    version = manifest.get("format_version")
    if version != TAPE_FORMAT_VERSION:
        raise TapeRefused(REFUSED_FORMAT_VERSION, f"version {version!r}, this code reads {TAPE_FORMAT_VERSION}")
    calls, intact = _read_stream(directory / STREAM_FILE)
    return TapeReader(directory, manifest, calls, intact)


def _read_stream(path: Path) -> tuple[list[TapedCall], bool]:
    """Every whole record of the stream, and whether the stream ended as a finished tape's does."""
    blobs: dict[str, str] = {}
    calls: list[TapedCall] = []
    try:
        handle = gzip.open(path, "rb")
    except OSError as exc:
        raise TapeRefused(REFUSED_STREAM_UNREADABLE, type(exc).__name__) from exc
    try:
        with handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    return calls, False
                record = json.loads(line)
                if record.get("type") == "blob":
                    blobs[str(record["digest"])] = str(record["text"])
                elif record.get("type") == "call":
                    calls.append(
                        TapedCall(
                            sequence=int(record["sequence"]),
                            kind=str(record["kind"]),
                            stage=str(record["stage"]),
                            purpose=str(record["purpose"]),
                            sent_at=datetime.fromisoformat(str(record["sent_at"])),
                            seconds=float(record["seconds"]),
                            question=_restored(record["question"], blobs),
                            answer=_restored(record["answer"], blobs),
                        )
                    )
    except FileNotFoundError as exc:
        raise TapeRefused(REFUSED_STREAM_UNREADABLE, type(exc).__name__) from exc
    except (EOFError, OSError, zlib.error, ValueError, KeyError, TypeError, AttributeError):
        # The stream of a start that died, or a damaged tail: the records before it stand.
        return calls, False
    return calls, True


def scanned_parts(directory: Path) -> list[tuple[str, str | bytes, bool]]:
    """The parts of the tape in *directory* the scan reads one by one, and whether for shapes too (#1366).

    Each string of the manifest and of each question is what AutoScout sent,
    read for credential shapes as well as for the known values; the bytes a
    failure record keeps in base64 (#1365) are read for the known values. A
    stream a dying start cut short gives its whole records.
    """
    manifest = json.loads(readable_bytes(directory / MANIFEST_FILE).decode("utf-8"))
    parts: list[tuple[str, str | bytes, bool]] = [(MANIFEST_FILE, text, True) for text in leaves(manifest)]
    stream = directory / STREAM_FILE
    if stream.is_file():
        calls, _intact = _read_stream(stream)
        for call in calls:
            parts += [(STREAM_FILE, text, True) for text in leaves(call.question)]
            parts += [(STREAM_FILE, data, True) for data in encoded_bytes(call.question)]
            parts += [(STREAM_FILE, data, False) for data in encoded_bytes(call.answer)]
    return parts


# -- The weekly config's switch ------------------------------------------------------


def run_tape_config_errors(config: Mapping[str, Any]) -> list[str]:
    """Why the ``run_tape`` value of *config* is not usable; empty when it is, or is absent."""
    if RUN_TAPE_CONFIG_KEY not in config:
        return []
    return _switch_errors(config[RUN_TAPE_CONFIG_KEY]) + retention_limits(config)[1]


def _switch_errors(value: Any) -> list[str]:
    """Why *value* cannot say what to record: these leave the night untaped."""
    if not isinstance(value, dict):
        return [f"'{RUN_TAPE_CONFIG_KEY}' must be an object such as {{\"{RECORD_FIELD}\": true}}"]
    errors = [f"'{RUN_TAPE_CONFIG_KEY}' has an unknown field '{name}'" for name in value if name not in _CONFIG_FIELDS]
    if RECORD_FIELD in value:
        errors.extend(_selection_errors(value[RECORD_FIELD]))
    return errors


def _selection_errors(record: Any) -> list[str]:
    """Why *record* is neither true or false nor an object naming the stages taped per kind (#1364)."""
    field = f"'{RUN_TAPE_CONFIG_KEY}.{RECORD_FIELD}'"
    if isinstance(record, bool):
        return []
    if not isinstance(record, dict):
        return [f'{field} must be true or false, or an object such as {{"{WEB_REQUEST}": ["isbn-completion"]}}']
    errors = [f"{field} has an unknown kind '{kind}'" for kind in record if kind not in TAPE_KINDS]
    for kind in TAPE_KINDS:
        stages = record.get(kind, False)
        if isinstance(stages, bool):
            continue
        if not isinstance(stages, list) or not all(isinstance(stage, str) and stage.strip() for stage in stages):
            errors.append(f"{field}.{kind} must be true or false, or a list of stage names")
    return errors


def recording_requested(config: Any) -> bool | None:
    """Whether *config* asks for a tape: ``True``, ``False`` (off or absent), or ``None`` for an unusable value.

    An unusable retention limit is not one: the night is taped and the
    limit's default applies (:func:`retention_limits`).
    """
    selection = tape_selection(config)
    return None if selection is None else selection.anything


@dataclass(frozen=True)
class TapeSelection:
    """Which stages a start tapes, per kind of question (#1364).

    ``stages`` maps a kind to ``None`` for every stage, or to the names of the
    stages taped; a kind it does not name is taped in no stage.
    ``{"record": true}`` tapes every kind in every stage, as before the web
    tape existed; ``{"record": {"model": true, "web": ["isbn-completion"]}}``
    tapes the model calls of every stage and the web requests of one, so the
    web recorder can be turned on one stage at a time.
    """

    stages: Mapping[str, frozenset[str] | None]

    @classmethod
    def everything(cls) -> TapeSelection:
        return cls({kind: None for kind in TAPE_KINDS})

    def tapes(self, kind: str, stage: str) -> bool:
        """Whether a question of *kind* asked in *stage* is taped."""
        if kind not in self.stages:
            return False
        stages = self.stages[kind]
        return stages is None or stage in stages

    def wants(self, kind: str) -> bool:
        """Whether any stage tapes questions of *kind*."""
        return kind in self.stages and self.stages[kind] != frozenset()

    @property
    def anything(self) -> bool:
        return any(self.wants(kind) for kind in TAPE_KINDS)

    @property
    def whole(self) -> bool:
        """Every kind is taped in every stage: a night that can be replayed whole."""
        return all(kind in self.stages and self.stages[kind] is None for kind in TAPE_KINDS)

    def describe(self) -> dict[str, Any]:
        """The manifest's account: per kind ``true`` (every stage), ``false``, or the stage names."""
        described: dict[str, Any] = {}
        for kind in TAPE_KINDS:
            stages = self.stages.get(kind, frozenset())
            described[kind] = True if stages is None else (sorted(stages) if stages else False)
        return described


def tape_selection(config: Any) -> TapeSelection | None:
    """What *config* asks to tape; nothing when the key is absent or off, ``None`` for an unusable value."""
    if not isinstance(config, Mapping) or RUN_TAPE_CONFIG_KEY not in config:
        return TapeSelection({})
    value = config[RUN_TAPE_CONFIG_KEY]
    if _switch_errors(value):
        return None
    record = value.get(RECORD_FIELD, False)
    if isinstance(record, bool):
        return TapeSelection.everything() if record else TapeSelection({})
    stages: dict[str, frozenset[str] | None] = {}
    for kind in TAPE_KINDS:
        named = record.get(kind, False)
        if named is True:
            stages[kind] = None
        elif isinstance(named, list) and named:
            stages[kind] = frozenset(stage.strip() for stage in named)
    return TapeSelection(stages)


@dataclass(frozen=True)
class RetentionLimits:
    """How many nights of tapes to keep, and how many bytes all the tapes may take."""

    nights: int = DEFAULT_KEEP_NIGHTS
    total_bytes: int = DEFAULT_KEEP_GIGABYTES * BYTES_PER_GIGABYTE


def retention_limits(config: Any) -> tuple[RetentionLimits, list[str]]:
    """The retention limits *config* sets, and why any of its values is unusable.

    A limit the config does not name, or names with an unusable value, is its
    default; an unusable value never stops a night.
    """
    value = config.get(RUN_TAPE_CONFIG_KEY) if isinstance(config, Mapping) else None
    if not isinstance(value, dict):
        return RetentionLimits(), []
    defaults = RetentionLimits()
    nights, total_bytes, errors = defaults.nights, defaults.total_bytes, []
    if KEEP_NIGHTS_FIELD in value:
        kept = value[KEEP_NIGHTS_FIELD]
        if isinstance(kept, int) and not isinstance(kept, bool) and kept >= 1:
            nights = kept
        else:
            errors.append(f"'{RUN_TAPE_CONFIG_KEY}.{KEEP_NIGHTS_FIELD}' must be a whole number of at least 1")
    if KEEP_GIGABYTES_FIELD in value:
        size = value[KEEP_GIGABYTES_FIELD]
        if isinstance(size, int | float) and not isinstance(size, bool) and math.isfinite(size) and size > 0:
            total_bytes = max(1, int(size * BYTES_PER_GIGABYTE))
        else:
            errors.append(f"'{RUN_TAPE_CONFIG_KEY}.{KEEP_GIGABYTES_FIELD}' must be a number of gigabytes above 0")
    return RetentionLimits(nights=nights, total_bytes=total_bytes), errors


# -- The taped nights and their retention -------------------------------------------

# The name a recorder gives a tape's directory: the night's date, the start's
# UTC time and which start it is, with a numbered suffix when the name was taken.
_TAPE_NAME = re.compile(
    r"(?P<night>\d{4}-\d{2}-\d{2})_(?P<stamp>\d{8}T\d{12}Z)_"
    rf"(?P<kind>{START_FIRST}|{START_SECOND_ATTEMPT}|{START_RESTART_ON_UPDATED_CODE})(?:-\d+)?"
)


@dataclass(frozen=True)
class TapedStart:
    """One start of a night as its tape's manifest tells it."""

    directory: Path
    kind: str
    started_at: datetime
    # The manifest says the start finished its tape; reading it may still find a damaged stream.
    complete: bool
    # The start's run reached canonical persistence: this tape produced the published result.
    published: bool
    published_commit: str
    # The run's outcome, once the start reached the repository finalization; empty before.
    outcome: str
    # The state the start ran on, the date it ran as, and the kinds of question it recorded (#1363).
    state_commit: str = ""
    operation_date: str = ""
    kinds: tuple[str, ...] = ()
    # Empty when the start taped every kind in every stage; otherwise what it taped (#1364).
    partial: str = ""


@dataclass(frozen=True)
class TapedNight:
    """All the starts of one night, in the order they started."""

    night: str
    starts: tuple[TapedStart, ...]

    @property
    def published_start(self) -> TapedStart | None:
        """The start that produced the night's published result: the last one published, if any."""
        published = [start for start in self.starts if start.published]
        return published[-1] if published else None


def list_taped_nights(shelf: Path) -> list[TapedNight]:
    """The taped nights under *shelf*, oldest first; empty when there is none.

    A directory is a tape when it has a tape's name and a readable manifest;
    anything else under *shelf* is not listed. Raises :class:`OSError` when
    *shelf* exists and cannot be listed.
    """
    starts = [start for start, _size in _scan_shelf(shelf, measure=False)[0]]
    return _nights(starts)


def _nights(starts: list[TapedStart]) -> list[TapedNight]:
    by_night: dict[str, list[TapedStart]] = {}
    for start in starts:
        by_night.setdefault(_night_of(start), []).append(start)
    return [
        TapedNight(night, tuple(sorted(found, key=lambda start: (start.started_at, start.directory.name))))
        for night, found in sorted(by_night.items())
    ]


def _night_of(start: TapedStart) -> str:
    match = _TAPE_NAME.fullmatch(start.directory.name)
    return match.group("night") if match else ""


def _scan_shelf(shelf: Path, *, measure: bool) -> tuple[list[tuple[TapedStart, int]], int]:
    """Every tape directly under *shelf* with its size, and the size of everything under *shelf*.

    Sizes are measured only when *measure* is set. Nothing is followed
    through a symbolic link. Raises :class:`OSError` when a directory cannot
    be listed or measured.
    """
    if not shelf.is_dir():
        return [], 0
    tapes: list[tuple[TapedStart, int]] = []
    total = 0
    with os.scandir(shelf) as entries:
        for entry in entries:
            is_directory = entry.is_dir(follow_symlinks=False)
            size = 0
            if measure:
                size = _tree_size(Path(entry.path)) if is_directory else entry.stat(follow_symlinks=False).st_size
            total += size
            start = _taped_start(Path(entry.path)) if is_directory else None
            if start is not None:
                tapes.append((start, size))
    return tapes, total


def _tree_size(directory: Path) -> int:
    total = 0
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                total += _tree_size(Path(entry.path))
            else:
                total += entry.stat(follow_symlinks=False).st_size
    return total


def _taped_start(directory: Path) -> TapedStart | None:
    """The start whose tape is *directory*; ``None`` when it is not a tape this module wrote."""
    match = _TAPE_NAME.fullmatch(directory.name)
    if match is None:
        return None
    try:
        date.fromisoformat(match.group("night"))
        started_at = datetime.strptime(match.group("stamp"), "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)
        manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(manifest, dict):
        return None
    published = manifest.get("published") is True
    counts = manifest.get("stage_counts")
    kinds = (
        {kind for stage in counts.values() if isinstance(stage, dict) for kind in stage}
        if isinstance(counts, dict)
        else set()
    )
    return TapedStart(
        directory=directory,
        kind=match.group("kind"),
        started_at=started_at,
        complete=manifest.get("complete") is True,
        published=published,
        published_commit=str(manifest.get("published_commit") or "") if published else "",
        outcome=str(manifest.get("outcome") or ""),
        state_commit=str(manifest.get("state_commit") or ""),
        operation_date=str(manifest.get("operation_date") or match.group("night")),
        kinds=tuple(sorted(str(kind) for kind in kinds)),
        partial=_partial_selection(manifest.get("selection")),
    )


def _partial_selection(selection: Any) -> str:
    """What a start taped, when it did not tape every kind in every stage; empty when it did or does not say."""
    if not isinstance(selection, dict) or all(selection.get(kind) is True for kind in TAPE_KINDS):
        return ""
    parts = []
    for kind in TAPE_KINDS:
        stages = selection.get(kind)
        if stages is True:
            parts.append(f"{kind}: every stage")
        elif isinstance(stages, list) and stages:
            parts.append(f"{kind}: {', '.join(str(stage) for stage in stages)}")
        else:
            parts.append(f"{kind}: none")
    return "; ".join(parts)


@dataclass(frozen=True)
class PruneReport:
    """What one pruning did: the nights it removed, what is left, and why it stopped short, if it did."""

    removed_nights: tuple[str, ...]
    kept_nights: int
    total_bytes: int
    limits: RetentionLimits
    failure: str | None = None

    def detail(self) -> dict[str, Any]:
        """The workflow log's account of the pruning."""
        return {
            "removed_nights": list(self.removed_nights),
            "kept_nights": self.kept_nights,
            "total_bytes": self.total_bytes,
            "keep_nights": self.limits.nights,
            "keep_bytes": self.limits.total_bytes,
        }


def prune_taped_nights(
    shelf: Path,
    limits: RetentionLimits,
    *,
    current_night: str = "",
    current_tape: Path | None = None,
) -> PruneReport:
    """Remove the oldest nights under *shelf* until the tapes are within *limits*; never raises.

    The size counted is everything under *shelf*. A night's starts are
    removed together. The current night (by its date, or because it holds
    *current_tape*) is never removed, and nothing that is not a tape is ever
    removed or counted as a night. A failure stops the pruning where it is
    and is named in the report; the next night tries again.
    """
    try:
        tapes, total = _scan_shelf(shelf, measure=True)
    except OSError:
        return PruneReport((), 0, 0, limits, REASON_PRUNE_LIST_FAILED)
    except Exception:
        return PruneReport((), 0, 0, limits, REASON_RECORDER_FAILED)
    sizes = {start.directory: size for start, size in tapes}
    nights = _nights([start for start, _size in tapes])
    kept = len(nights)
    removed: list[str] = []
    failure: str | None = None
    for night in nights:
        if kept <= limits.nights and total <= limits.total_bytes:
            break
        if night.night == current_night or any(start.directory == current_tape for start in night.starts):
            continue
        try:
            for start in night.starts:
                _remove_tape(start.directory)
                total -= sizes[start.directory]
        except OSError:
            failure = REASON_PRUNE_REMOVE_FAILED
            break
        except Exception:
            failure = REASON_RECORDER_FAILED
            break
        kept -= 1
        removed.append(night.night)
    return PruneReport(tuple(removed), kept, total, limits, failure)


def _remove_tape(directory: Path, *, attempts: int = 1) -> None:
    """Remove one tape directory; a symbolic link is never followed.

    With more than one attempt, a removal that a file written meanwhile made
    fail is tried again (#1366: a request still finishing as its tape is deleted).
    """
    for attempt in range(1, attempts + 1):
        if directory.is_symlink() or not directory.is_dir():
            raise NotADirectoryError(str(directory))
        try:
            shutil.rmtree(directory)
            return
        except OSError:
            if attempt == attempts:
                raise


# -- The facts of a night ------------------------------------------------------------


def night_facts(repository: Path, config_path: Path) -> dict[str, Any]:
    """The manifest's facts about the code, state, config and models a start runs with.

    Each fact that cannot be read is empty: a missing fact never stops the
    recording, let alone the night.
    """
    return {
        "code_commit": _code_commit(),
        "state_commit": _git_head(repository),
        "config_sha256": _config_digest(config_path),
        "model_pins": _model_pins(),
        # Empty for a variable the night did not have; a replay then has none either (#1364).
        "replay_environment": {name: os.environ.get(name, "") for name in REPLAY_ENVIRONMENT},
        # The names of the credentials the night had, never a value: a replay gives each a placeholder (#1366).
        CREDENTIALS_FIELD: held_names(),
    }


def _git_head(directory: Path) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(directory), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return completed.stdout.strip() if completed.returncode == 0 else ""


def _code_commit() -> str:
    """The commit of the running code: the last passing code's snapshot stamp, or the code checkout's HEAD."""
    from autoscout.code_gate_fallback import SNAPSHOT_STAMP
    from autoscout.repository_root import code_root

    root = code_root()
    try:
        stamp = json.loads((root / SNAPSHOT_STAMP).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _git_head(root)
    return str(stamp.get("commit", "")) if isinstance(stamp, dict) else ""


def _config_digest(config_path: Path) -> str:
    """A digest of the effective config: the file with its portfolio resolved, or the file's bytes."""
    from autoscout.config import resolve_weekly_portfolio_or_raise

    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        resolved = resolve_weekly_portfolio_or_raise(raw, config_path) if isinstance(raw, dict) else raw
        canonical = json.dumps(resolved, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except (OSError, ValueError, TypeError):
        pass
    try:
        return hashlib.sha256(config_path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _model_pins() -> dict[str, dict[str, str]]:
    from autoscout.codex_model_pin import ModelPinError
    from autoscout.codex_model_pin import load_stage_model_pins

    try:
        pins = load_stage_model_pins()
    except (ModelPinError, OSError):
        return {}
    return {
        role: {"model": pin.model, "reasoning_effort": pin.reasoning_effort, "backend": pin.backend}
        for role, pin in pins.items()
    }


# -- The stage a thread asks in -----------------------------------------------------

_THREAD = threading.local()


def thread_stage() -> str | None:
    """The stage bound to the calling thread (:func:`in_stage`), ``None`` for the stage the run is in."""
    stage = getattr(_THREAD, "stage", None)
    return stage if isinstance(stage, str) else None


def in_stage(stage: str, function: Callable[..., Any]) -> Callable[..., Any]:
    """*function*, made to ask its questions in *stage* on whatever thread runs it (#1364).

    A stage that runs on a thread of its own beside the stage the run is in
    (the Kirkus pass beside capture) binds its stage this way, so that its
    web requests go to its own cassette and nothing is mixed. Without a tape
    it changes nothing.
    """

    def run(*args: Any, **kwargs: Any) -> Any:
        saved = getattr(_THREAD, "stage", None)
        _THREAD.stage = stage
        try:
            return function(*args, **kwargs)
        finally:
            _THREAD.stage = saved

    return run


def keeping_stage(function: Callable[..., Any]) -> Callable[..., Any]:
    """*function*, made to keep the calling thread's bound stage on the thread it is handed to."""
    stage = thread_stage()
    return function if stage is None else in_stage(stage, function)


# -- The recorder of a weekly run ----------------------------------------------------


@dataclass(frozen=True)
class RunTapeProblem:
    """Why a night is untaped (``untaped``) or its tape incomplete (``incomplete``)."""

    status: str
    reason_code: str
    # What the workflow log says beside the reason, when anything: never a value.
    detail: Mapping[str, Any] | None = None


class RunTapeRecorder:
    """The recorder one start of a weekly run opens. It never raises.

    The tape directory is created on the first thing to record, so a start
    that stops before any stage leaves no tape. Each call is counted under
    the stage the run was in when the call was sent (:meth:`enter_stage`).
    A failure leaves the night untaped (the tape could not be created) or the
    tape incomplete, and is reported once by :meth:`drain_problems`.

    Before the run's commit, :meth:`prune` removes the oldest nights' tapes
    beyond *retention* (#1370), and :meth:`note_result` tells the recorder the
    run's outcome and whether it published, for the final manifest.
    *retention_unusable* reports that the config's limits fell back to their
    defaults.

    Nothing reaches the tape that *scrubber* (by default the credentials this
    process holds, read when the tape is created) has not cleaned (#1366).
    :meth:`scan` reads the stored tape again; a finding deletes it, and from
    then on the start records nothing. :meth:`close` scans what was written
    since the last scan.
    """

    def __init__(
        self,
        shelf: Path,
        *,
        start: Mapping[str, Any],
        facts: Callable[[], Mapping[str, Any]],
        initial_stage: str,
        now: Callable[[], datetime] | None = None,
        retention: RetentionLimits | None = None,
        retention_unusable: bool = False,
        selection: TapeSelection | None = None,
        scrubber: Scrubber | None = None,
    ) -> None:
        self._shelf = shelf
        self._scrubber = scrubber
        # How much was recorded when the tape was last scanned clean; ``None`` before the first scan.
        self._scanned: int | None = None
        self._discarded = False
        # What the config asks to tape (#1364); everything unless it names stages.
        self.selection = selection if selection is not None else TapeSelection.everything()
        self._web: Any = None
        self._web_fields: dict[str, Any] = {}
        self._retention = retention if retention is not None else RetentionLimits()
        self._start = dict(start)
        self._facts = facts
        self._now = now if now is not None else elapsed_time.utc_now
        self._started_at = self._now()
        self._lock = threading.RLock()
        self._stage = initial_stage
        # The points the night reached, with their seconds since the start (#1369): a replay's clock keeps to them.
        self._checkpoints: list[list[Any]] = []
        self._operation: dict[str, str] = {}
        # Until the run says otherwise, the start has not published (#1370).
        self._result: dict[str, Any] = {"published": False}
        self._writer: TapeWriter | None = None
        self._untaped = False
        self._incomplete = False
        self._closed = False
        self._problems: list[RunTapeProblem] = []
        self._reported: set[str] = set()
        if retention_unusable:
            self._report(STATUS_DEFAULT_LIMITS, REASON_RETENTION_INVALID)

    @classmethod
    def refused(cls, reason_code: str) -> RunTapeRecorder:
        """A recorder that records nothing and reports *reason_code*: the night is untaped."""
        recorder = cls(Path(), start={}, facts=dict, initial_stage="", selection=TapeSelection({}))
        recorder._fail(reason_code, untaped=True)
        return recorder

    @property
    def directory(self) -> Path | None:
        """The tape's directory, once it was created; ``None`` again once the scan deleted it."""
        writer = self._writer
        return writer.directory if writer is not None and not self._discarded else None

    @property
    def scrubber(self) -> Scrubber:
        """What cleans everything this start stores: the credentials of this process, read once (#1366)."""
        with self._lock:
            if self._scrubber is None:
                self._scrubber = Scrubber.of_this_process()
            return self._scrubber

    def note_operation(self, operation_id: str, operation_date: str) -> None:
        """Name the night the start runs, for the manifest and the directory's name."""
        with self._lock:
            self._operation = {"operation_id": str(operation_id), "operation_date": str(operation_date)}

    @property
    def stage(self) -> str:
        """The stage a question is counted under: the one bound to the asking thread, or the run's."""
        return thread_stage() or self._stage

    def enter_stage(self, stage: str) -> None:
        """Count the calls sent from now on under *stage*, and checkpoint the manifest."""
        self._checkpoint_web()
        self.note_checkpoint(checkpoint_label(stage))
        try:
            with self._lock:
                self._stage = str(stage)
                writer = self._open_writer()
                if writer is not None:
                    writer.checkpoint(**self._manifest_fields())
        except TapeWriteError as exc:
            self._fail(exc.reason_code)
        except Exception:
            self._fail(REASON_RECORDER_FAILED)

    def note_checkpoint(self, label: str) -> None:
        """Keep the time the night reached the point *label* (#1369), for the manifest; never raises."""
        try:
            seconds = (self._now() - self._started_at).total_seconds()
            with self._lock:
                self._checkpoints.append([str(label), round(max(0.0, seconds), 6)])
        except Exception:
            self._fail(REASON_RECORDER_FAILED)

    def save_model_call(
        self,
        question: Mapping[str, Any],
        answer: Mapping[str, Any],
        *,
        purpose: str,
        sent_at: datetime,
        seconds: float,
    ) -> None:
        """Record one finished model call; the model client calls this for every call it runs."""
        try:
            with self._lock:
                stage = self._stage
                if not self.selection.tapes(MODEL_CALL, stage):
                    return
                writer = self._open_writer()
            # Saved outside the recorder's lock: the writer has its own, and
            # holds it only while one record is written.
            if writer is None:
                return
            writer.save(MODEL_CALL, question, answer, stage=stage, purpose=purpose, sent_at=sent_at, seconds=seconds)
        except TapeWriteError as exc:
            self._fail(exc.reason_code)
        except Exception:
            self._fail(REASON_RECORDER_FAILED)

    def save_result(self, name: str, answer: Mapping[str, Any], *, sent_at: datetime, seconds: float) -> None:
        """Record what the pass *name* gave the night (#1367), counted under the pass's own name."""
        try:
            with self._lock:
                writer = self._open_writer()
            if writer is None:
                return
            writer.save(
                SAVED_RESULT,
                saved_result_question(name),
                answer,
                stage=str(name),
                purpose=str(name),
                sent_at=sent_at,
                seconds=seconds,
            )
        except TapeWriteError as exc:
            self._fail(exc.reason_code)
        except Exception:
            self._fail(REASON_RECORDER_FAILED)

    def lost_result(self) -> None:
        """A pass gave the night a result that could not be saved: the tape is incomplete.

        The tape is created first when this is the first thing of the night
        to record, so the loss shows on an incomplete tape, not as an untaped night.
        """
        try:
            with self._lock:
                self._open_writer()
        except Exception:
            pass
        self._fail(REASON_RESULT_NOT_SAVED)

    def note_result(self, *, outcome: str, published: bool, published_commit: str = "") -> None:
        """The run's outcome, and whether canonical persistence completed with *published_commit*.

        Written into the final manifest, so the manifests of a night's starts
        show which start produced the published result.
        """
        with self._lock:
            self._result = {
                "outcome": str(outcome),
                "published": bool(published),
                "published_commit": str(published_commit) if published else "",
            }

    def prune(self) -> PruneReport | None:
        """Remove the oldest nights' tapes beyond the retention limits; ``None`` when this start records no tape.

        The night being recorded is never removed. Never raises: a failure is
        named in the report.
        """
        with self._lock:
            writer = self._writer
            if writer is None or self._untaped or self._discarded:
                return None
            night = self._operation.get("operation_date", "")
        return prune_taped_nights(self._shelf, self._retention, current_night=night, current_tape=writer.directory)

    def lost_model_call(self) -> None:
        """A call ran that could not be recorded: the tape is incomplete."""
        self._fail(REASON_CALL_NOT_RECORDED)

    # The web tape (#1364): :mod:`autoscout.web_tape` keeps the cassettes in the
    # tape's directory and reports to the recorder through these.

    def refuse(self, reason_code: str) -> None:
        """The night cannot be taped as the config asks: it is untaped, with *reason_code*."""
        self._fail(reason_code, untaped=True)

    def attach_web(self, web: Any) -> None:
        """Keep *web*'s cassettes with the tape: its ``checkpoint()`` and ``finish()`` give the manifest's fields."""
        with self._lock:
            self._web = web

    def web_directory(self) -> Path | None:
        """The directory of the web tape, the tape created if need be; ``None`` once the night is untaped."""
        try:
            with self._lock:
                writer = self._open_writer()
            return writer.directory / WEB_DIRECTORY if writer is not None else None
        except Exception:
            self._fail(REASON_RECORDER_FAILED)
            return None

    def count_web_request(self, stage: str) -> None:
        """Count one web request recorded in *stage*."""
        writer = self._writer
        if writer is not None:
            writer.count(WEB_REQUEST, stage)

    def count_door_refusal(self) -> None:
        """Count one Web Door refusal kept on the web tape (#1422): not a question, but the scan must read it."""
        writer = self._writer
        if writer is not None:
            writer.kept()

    def lost_web_request(self, reason_code: str = REASON_WEB_REQUEST_NOT_RECORDED) -> None:
        """A web request ran that could not be recorded whole: the tape is incomplete."""
        self._fail(reason_code)

    def _checkpoint_web(self, *, finish: bool = False) -> None:
        with self._lock:
            web = self._web
        if web is None:
            return
        try:
            fields = dict(web.finish() if finish else web.checkpoint())
        except Exception:
            self._fail(REASON_RECORDER_FAILED)
            return
        with self._lock:
            self._web_fields = fields

    def drain_problems(self) -> list[RunTapeProblem]:
        """The problems reported since the last drain, each reason once per start."""
        with self._lock:
            problems, self._problems = self._problems, []
        return problems

    def close(self, *, complete: bool) -> None:
        """Finish the tape: complete only when the start ended normally and nothing was lost; then scan it."""
        self._checkpoint_web(finish=True)
        try:
            with self._lock:
                if self._closed:
                    return
                self._closed = True
                writer = self._writer
                if writer is None or self._discarded:
                    return
                writer.finish(complete=complete and not self._incomplete, **self._manifest_fields())
        except TapeWriteError as exc:
            self._fail(exc.reason_code)
        except Exception:
            self._fail(REASON_RECORDER_FAILED)
        self.scan()

    # The scan after the run (#1366).

    def scan(self) -> None:
        """Read the stored tape for anything that must not be on it; a finding deletes the tape. Never raises.

        After a clean scan, a later one reads only the manifest when nothing
        was recorded in between, and the whole tape again otherwise. A scan
        that cannot read the tape deletes it too: an unread tape is never kept.
        """
        with self._lock:
            writer = self._writer
            if writer is None or self._discarded or self._untaped:
                return
            recorded = writer.recorded
            whole = self._scanned != recorded
        # Counted first, then saved: every web request counted is on the disk the scan reads.
        self._checkpoint_web()
        try:
            scrubber = self.scrubber
            scan = scan_tape if whole else scan_manifest
            finding = scan(writer.directory, scrubber)
        except Exception:
            self._discard(REASON_SCAN_FAILED)
            return
        if finding is not None:
            self._discard(REASON_SCAN_FINDING, finding.detail())
            return
        with self._lock:
            self._scanned = recorded

    def _discard(self, reason_code: str, detail: Mapping[str, Any] | None = None) -> None:
        """Delete the start's tape and record nothing more; logged as ``deleted``, or ``delete_failed``."""
        with self._lock:
            if self._discarded:
                return
            self._discarded = True
            writer, web = self._writer, self._web
        if web is not None:
            try:
                web.abandon()
            except Exception:
                pass
        if writer is None:
            return
        writer.abandon()
        try:
            _remove_tape(writer.directory, attempts=3)
        except Exception:
            self._report(STATUS_DELETE_FAILED, REASON_DELETE_FAILED, {**(detail or {}), "cause": reason_code})
            return
        self._report(STATUS_DELETED, reason_code, detail)

    def _open_writer(self) -> TapeWriter | None:
        """The tape's writer, created on first use; ``None`` once the night is untaped or the tape broken or deleted."""
        if self._untaped or self._closed or self._discarded:
            return None
        if self._writer is not None:
            return self._writer
        try:
            facts = dict(self._facts())
        except Exception:
            facts = {}
        manifest = {
            **facts,
            **self._manifest_fields(),
            "started_at": self._started_at.astimezone(UTC).isoformat(),
            "start": dict(self._start),
        }
        try:
            self._writer = open_tape_for_writing(self._shelf, self._directory_name(), manifest, self.scrubber)
        except TapeWriteError as exc:
            self._fail(exc.reason_code, untaped=True)
            return None
        return self._writer

    def _manifest_fields(self) -> dict[str, Any]:
        return {
            **self._operation,
            **self._result,
            "selection": self.selection.describe(),
            CHECKPOINTS_FIELD: [list(item) for item in self._checkpoints],
            **self._web_fields,
        }

    def _directory_name(self) -> str:
        date = self._operation.get("operation_date") or "undated"
        stamp = self._started_at.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        return f"{date}_{stamp}_{self._start.get('kind') or START_FIRST}"

    def _fail(self, reason_code: str, *, untaped: bool = False) -> None:
        with self._lock:
            if self._discarded:
                return  # the tape is gone: what it could not record no longer matters
            if untaped or self._writer is None:
                self._untaped = True
            else:
                self._incomplete = True
            self._report(STATUS_UNTAPED if self._untaped else STATUS_INCOMPLETE, reason_code)

    def _report(self, status: str, reason_code: str, detail: Mapping[str, Any] | None = None) -> None:
        with self._lock:
            if reason_code in self._reported:
                return
            self._reported.add(reason_code)
            self._problems.append(RunTapeProblem(status, reason_code, dict(detail) if detail else None))


__all__ = [
    "BYTES_PER_GIGABYTE",
    "DEFAULT_KEEP_GIGABYTES",
    "DEFAULT_KEEP_NIGHTS",
    "KEEP_GIGABYTES_FIELD",
    "KEEP_NIGHTS_FIELD",
    "MANIFEST_FILE",
    "MODEL_CALL",
    "REASON_CALL_NOT_RECORDED",
    "REASON_CONFIG_INVALID",
    "REASON_DELETE_FAILED",
    "REASON_DIRECTORY_UNWRITABLE",
    "REASON_MANIFEST_WRITE_FAILED",
    "REASON_PRUNE_LIST_FAILED",
    "REASON_PRUNE_REMOVE_FAILED",
    "REASON_RECORDER_FAILED",
    "REASON_RECORD_NOT_SERIALISABLE",
    "REASON_RECORD_WRITE_FAILED",
    "REASON_RESULT_NOT_SAVED",
    "REASON_RETENTION_INVALID",
    "REASON_SCAN_FAILED",
    "REASON_SCAN_FINDING",
    "REASON_WEB_LIBRARY_MISSING",
    "REASON_WEB_REQUEST_NOT_RECORDED",
    "RECORD_FIELD",
    "REFUSED_FORMAT_VERSION",
    "REFUSED_MANIFEST_UNREADABLE",
    "REFUSED_STREAM_UNREADABLE",
    "REPLAY_ENVIRONMENT",
    "RUN_TAPE_CONFIG_KEY",
    "RUN_TAPE_STAGE",
    "SAVED_RESULT",
    "START_FIRST",
    "START_RESTART_ON_UPDATED_CODE",
    "START_SECOND_ATTEMPT",
    "STATUS_DEFAULT_LIMITS",
    "STATUS_DELETED",
    "STATUS_DELETE_FAILED",
    "STATUS_INCOMPLETE",
    "STATUS_PRUNED",
    "STATUS_PRUNE_FAILED",
    "STATUS_UNTAPED",
    "TAPE_DIRECTORY",
    "TAPE_FORMAT_VERSION",
    "TAPE_KINDS",
    "WEB_DIRECTORY",
    "WEB_REQUEST",
    "PruneReport",
    "RetentionLimits",
    "RunTapeProblem",
    "RunTapeRecorder",
    "TapeReader",
    "TapeRefused",
    "TapeSelection",
    "TapeWriteError",
    "TapeWriter",
    "TapedCall",
    "TapedNight",
    "TapedStart",
    "in_stage",
    "keeping_stage",
    "list_taped_nights",
    "night_facts",
    "open_tape",
    "open_tape_for_writing",
    "prune_taped_nights",
    "question_key",
    "recording_requested",
    "retention_limits",
    "run_tape_config_errors",
    "saved_result_question",
    "scanned_parts",
    "tape_selection",
    "thread_stage",
]

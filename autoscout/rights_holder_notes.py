"""The editor's notes on rights holders, kept as editor-authored state (#1259).

A note says what Housedb does not record about a rights-holder group: that
Ourhouse cannot work with it (kind ``cannot``), or that a division or route
works (kind ``works``). It holds the group's name, the kind, an ISO date and
the editor's wording verbatim. The review card shows each note of a group
the Candidate's ``publisher`` names, after the group's track record
(:mod:`autoscout.rights_holder_presentation`); a note is never a filter.

The notes live in ``rights-holder-notes.json`` in the state directory,
outside the State Store, as ``probable-duplicate-dismissals.json`` does::

    {"schema_version": 1, "notes": [{"id", "group", "kind", "date", "text"}, ...]}

in the order added. Until that file exists the notes in effect are the
rules file's seeded ``notes`` (:mod:`autoscout.rights_holder_groups`), each
with an id by the same rule. The first confirmed ``add`` or ``remove``
writes the file from the seed with the change applied; from then on the file
alone is in effect, even with no notes in it. Nothing else writes it.

A note's group is a rules-file group, by its canonical name, or a new name
(``--new-group``) stored as written: such a group names a Candidate whose
``publisher`` names it as whole words, and has no track record.

An unusable file is :class:`RightsHolderNotesError`: the commands refuse
without touching it, and the card shows no note at all, never the seed in
its place.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import asdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from autoscout.identity import normalize_author_identity
from autoscout.json_io import serialize_json
from autoscout.json_io import write_json
from autoscout.rights_holder_groups import NOTE_KINDS
from autoscout.rights_holder_groups import RULES_RELATIVE_PATH
from autoscout.rights_holder_groups import HolderGroup
from autoscout.rights_holder_groups import HolderRules
from autoscout.rights_holder_groups import RightsHolderRulesError
from autoscout.rights_holder_groups import is_group_name
from autoscout.rights_holder_groups import is_iso_day
from autoscout.rights_holder_groups import load_rules
from autoscout.rights_holder_groups import text_problem
from autoscout.safe_artifacts import bundle_write_lock

NOTES_FILENAME = "rights-holder-notes.json"
NOTES_INVALID = "rights_holder_notes_invalid"
SCHEMA_VERSION = 1
SOURCE_STATE = "state"
SOURCE_SEED = "seed"

_DOCUMENT_KEYS = frozenset({"schema_version", "notes"})
_NOTE_KEYS = frozenset({"id", "group", "kind", "date", "text"})
_ID = re.compile(r"rhn-[0-9a-f]{8,64}")
_ID_DIGITS = 8


class RightsHolderNotesError(ValueError):
    """The notes file is unreadable or malformed; the message names the file."""


@dataclass(frozen=True)
class Note:
    id: str
    group: str
    kind: str
    date: str
    text: str


@dataclass(frozen=True)
class NotesInEffect:
    source: str  # SOURCE_STATE or SOURCE_SEED
    notes: tuple[Note, ...]


def notes_path(state_dir: Path) -> Path:
    return state_dir / NOTES_FILENAME


def note_id(group: str, kind: str, day: str, text: str, taken: set[str]) -> str:
    """``rhn-`` and the first hex digits of a hash of the note, more of them while the id is taken."""
    digest = hashlib.sha256("\x1f".join((group, kind, day, text)).encode("utf-8")).hexdigest()
    for length in range(_ID_DIGITS, len(digest) + 1):
        candidate = f"rhn-{digest[:length]}"
        if candidate not in taken:
            return candidate
    raise ValueError("no free note id")  # sixty-four hex digits of a hash are never all taken


def seed_notes(rules: HolderRules | None) -> tuple[Note, ...]:
    """The rules file's notes, in its order, each with an id."""
    if rules is None:
        return ()
    taken: set[str] = set()
    notes: list[Note] = []
    for group in rules.groups:
        for seeded in group.notes:
            identifier = note_id(group.name, seeded.kind, seeded.date, seeded.text, taken)
            taken.add(identifier)
            notes.append(Note(identifier, group.name, seeded.kind, seeded.date, seeded.text))
    return tuple(notes)


def _note(value: Any, position: int) -> Note:
    where = f"{NOTES_FILENAME}: note {position}"
    if not isinstance(value, Mapping) or set(value) != _NOTE_KEYS:
        raise RightsHolderNotesError(f"{where} must have exactly id, group, kind, date and text")
    identifier, group, kind, day, text = (value[key] for key in ("id", "group", "kind", "date", "text"))
    if not isinstance(identifier, str) or not _ID.fullmatch(identifier):
        raise RightsHolderNotesError(f"{where}: id must be rhn- and hex digits")
    if not is_group_name(group):
        raise RightsHolderNotesError(f"{where}: group must be one line of text without surrounding spaces")
    if not isinstance(kind, str) or kind not in NOTE_KINDS:
        raise RightsHolderNotesError(f"{where}: kind must be cannot or works")
    if not is_iso_day(day):
        raise RightsHolderNotesError(f"{where}: date must be a day as YYYY-MM-DD")
    problem = text_problem(text)
    if problem is not None:
        raise RightsHolderNotesError(f"{where}: {problem}")
    return Note(identifier, group, kind, day, text)


def parse_notes(document: Any) -> tuple[Note, ...]:
    """The notes of a parsed notes document; :class:`RightsHolderNotesError` when it is malformed."""
    if not isinstance(document, Mapping) or set(document) != _DOCUMENT_KEYS:
        raise RightsHolderNotesError(f"{NOTES_FILENAME} must hold exactly schema_version and notes")
    # A bool is an int in Python, and 1.0 equals 1: only the integer itself is this schema.
    if type(document["schema_version"]) is not int or document["schema_version"] != SCHEMA_VERSION:
        raise RightsHolderNotesError(f"{NOTES_FILENAME}: schema_version must be {SCHEMA_VERSION}")
    if not isinstance(document["notes"], list):
        raise RightsHolderNotesError(f"{NOTES_FILENAME}: notes must be a list")
    notes = tuple(_note(value, position) for position, value in enumerate(document["notes"], start=1))
    ids = [note.id for note in notes]
    duplicates = sorted({identifier for identifier in ids if ids.count(identifier) > 1})
    if duplicates:
        raise RightsHolderNotesError(f"{NOTES_FILENAME}: note ids must be unique: {', '.join(duplicates)}")
    return notes


class _RepeatedKeyError(ValueError):
    """An object of the notes file repeats a key; the message is the key."""


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """One JSON object, refusing a repeated key: ``json.loads`` would keep the last value and drop the rest."""
    document: dict[str, Any] = {}
    for key, value in pairs:
        if key in document:
            raise _RepeatedKeyError(json.dumps(key, ensure_ascii=False))
        document[key] = value
    return document


def load_state_notes(state_dir: Path) -> tuple[Note, ...] | None:
    """The notes file's notes; ``None`` when there is no file; :class:`RightsHolderNotesError` when unusable."""
    path = notes_path(state_dir)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise RightsHolderNotesError(f"{NOTES_FILENAME} cannot be read") from error
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
    except _RepeatedKeyError as error:
        raise RightsHolderNotesError(f"{NOTES_FILENAME} repeats the key {error}") from error
    except UnicodeDecodeError as error:
        raise RightsHolderNotesError(f"{NOTES_FILENAME} is not UTF-8") from error
    except (ValueError, RecursionError) as error:
        raise RightsHolderNotesError(f"{NOTES_FILENAME} is not valid JSON") from error
    return parse_notes(document)


def notes_in_effect(state_dir: Path, rules: HolderRules | None) -> NotesInEffect:
    """The notes the card shows: the notes file's when it exists, else the rules file's seed.

    :class:`RightsHolderNotesError` when the file exists and is unusable; the
    seed never stands in for a broken file.
    """
    stored = load_state_notes(state_dir)
    if stored is not None:
        return NotesInEffect(SOURCE_STATE, stored)
    return NotesInEffect(SOURCE_SEED, seed_notes(rules))


def notes_check(state_dir: Path) -> dict[str, Any] | None:
    """What the weekly stage logs when the notes file is unusable; ``None`` when it is absent or loads."""
    try:
        load_state_notes(state_dir)
    except RightsHolderNotesError as error:
        return {"status": "failed", "reason": NOTES_INVALID, "notes_file": NOTES_FILENAME, "error": str(error)}
    return None


# --- Which Candidates a note is shown for -----------------------------------------------


def _rules_group(rules: HolderRules, name: str) -> HolderGroup | None:
    """The rules-file group whose name, normalised, is *name*'s; ``None`` when none or several are."""
    wanted = normalize_author_identity(name)
    found = [group for group in rules.groups if normalize_author_identity(group.name) == wanted]
    return found[0] if len(found) == 1 else None


def card_rules(rules: HolderRules, notes: Sequence[Note]) -> tuple[HolderRules, dict[str, tuple[Note, ...]]]:
    """The rules the card matches publishers with, and the notes in effect by the name of the group they show under.

    A note under a name that is no rules-file group adds a group of that
    name, whose only publisher alias is the name itself; it matches through
    the same normalisation and longer-alias rule as every other group.
    """
    by_group: dict[str, list[Note]] = {}
    extra: dict[str, HolderGroup] = {}
    for note in notes:
        group = _rules_group(rules, note.group)
        if group is None:
            alias = normalize_author_identity(note.group)
            key = next((name for name in extra if normalize_author_identity(name) == alias), note.group)
            if key not in extra and alias:
                extra[key] = HolderGroup(key, "publisher", (alias,), (), ())
            name = key
        else:
            name = group.name
        by_group.setdefault(name, []).append(note)
    extended = HolderRules((*rules.groups, *extra.values())) if extra else rules
    return extended, {name: tuple(found) for name, found in by_group.items()}


# --- The commands ---------------------------------------------------------------------


def _input_error(message: str) -> int:
    print(json.dumps({"status": "input_error", "error": message}, ensure_ascii=False, indent=2))
    return 2


def _print(payload: Mapping[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _readable(notes: Sequence[Note]) -> dict[str, Any]:
    """The notes file's document for *notes*, when it would read back; :class:`RightsHolderNotesError` otherwise.

    Run by the preview and by the write alike, so a preview never succeeds
    where the confirmed call must fail, and no file is written that no
    render and no later command could use.
    """
    document = {"schema_version": SCHEMA_VERSION, "notes": [asdict(note) for note in notes]}
    try:
        parse_notes(json.loads(serialize_json(document)))
    except (RightsHolderNotesError, ValueError) as error:
        raise RightsHolderNotesError(f"nothing can be written: the notes would not read back ({error})") from error
    return document


def _write(state_dir: Path, notes: Sequence[Note]) -> None:
    """Write *notes* as the file, only when it would read back (:func:`_readable`)."""
    write_json(notes_path(state_dir), _readable(notes))


def _rules() -> HolderRules:
    try:
        return load_rules()
    except RightsHolderRulesError as error:
        raise RightsHolderNotesError(
            f"the rights-holder rules file {RULES_RELATIVE_PATH.as_posix()} is unusable: {error}"
        ) from error


def _effect(state_dir: Path) -> NotesInEffect:
    """The notes in effect, reading the rules file only when the notes file does not exist."""
    stored = load_state_notes(state_dir)
    if stored is not None:
        return NotesInEffect(SOURCE_STATE, stored)
    return NotesInEffect(SOURCE_SEED, seed_notes(_rules()))


def list_notes(state_dir: Path, *, json_output: bool = False) -> int:
    """Print the notes in effect; exit 0, or 2 when the notes file (or, without it, the rules file) is unusable."""
    if not state_dir.is_dir():
        return _input_error(f"state directory not found: {state_dir}")
    try:
        effect = _effect(state_dir)
    except RightsHolderNotesError as error:
        return _input_error(str(error))
    if json_output:
        _print({"source": effect.source, "notes": [asdict(note) for note in effect.notes]})
        return 0
    where = NOTES_FILENAME if effect.source == SOURCE_STATE else RULES_RELATIVE_PATH.as_posix()
    print(f"source={effect.source} ({where})")
    for note in effect.notes:
        print("\t".join((note.id, note.group, note.kind, note.date, note.text)))
    if not effect.notes:
        print("no notes")
    return 0


def _new_group_name(rules: HolderRules, notes: Sequence[Note], name: str) -> str:
    """The name a ``--new-group`` note is stored under; ValueError when refused.

    A name already used by an editor-created group keeps that group's first
    spelling. Any other name that names a group the card matches with, from
    the rules file or created by the editor, is refused: its longer alias
    would outweigh that group's own on such a publisher and hide the group's
    record or notes.
    """
    exact = _rules_group(rules, name)
    if exact is not None:
        raise ValueError(f"{name} already names a rights-holder group ({exact.name}): add the note under it")
    alias = normalize_author_identity(name)
    if not alias:
        raise ValueError("a new group name needs letters or digits")
    created = [note.group for note in notes if _rules_group(rules, note.group) is None]
    known = next((group for group in created if normalize_author_identity(group) == alias), None)
    if known is not None:
        return known
    named = card_rules(rules, notes)[0].groups_for_publisher(name)
    if named:
        names = "; ".join(group.name for group in named)
        raise ValueError(
            f"{name} already names a rights-holder group ({names}): add the note under it, without --new-group"
        )
    return name


def _resolve_group(rules: HolderRules, notes: Sequence[Note], text: str, new_group: bool) -> tuple[str, bool]:
    """The group name a note is stored under and whether it is a new name; ValueError when refused.

    An exact group name resolves to itself before any alias is read, so the
    confirmed call given the name the preview showed stores under that group.
    """
    name = text.strip()
    if not is_group_name(name):
        raise ValueError("the group must be one non-blank line of text that can be written as UTF-8")
    if new_group:
        return _new_group_name(rules, notes, name), True
    exact = _rules_group(rules, name)
    if exact is not None:
        return exact.name, False
    matches = rules.groups_for_publisher(name)
    if len(matches) == 1:
        return matches[0].name, False
    if matches:
        names = "; ".join(group.name for group in matches)
        raise ValueError(f"{name} names several rights-holder groups: {names}. Name one of them")
    raise ValueError(f"{name} names no rights-holder group; pass --new-group to add a note under a new name")


@dataclass(frozen=True)
class NoteRequest:
    group: str
    kind: str
    text: str
    day: str | None = None
    new_group: bool = False


def _checked(request: NoteRequest, confirmed_by_editor: bool) -> tuple[str, str]:
    """The stripped text and the day of *request*; ValueError when either is refused.

    A confirmed add names its day: a preview before midnight and a
    confirmation after it would otherwise store another day and id than the
    editor confirmed.
    """
    if confirmed_by_editor and request.day is None:
        raise ValueError("a confirmed add needs --date: pass the date the preview showed in note.date")
    if request.kind not in NOTE_KINDS:
        raise ValueError("--kind must be cannot or works")
    text = request.text.strip() if isinstance(request.text, str) else request.text
    problem = text_problem(text)
    if problem is not None:
        raise ValueError(problem)
    day = date.today().isoformat() if request.day is None else request.day
    if not is_iso_day(day):
        raise ValueError("--date must be a real day as YYYY-MM-DD")
    return text, day


def _locked(state_dir: Path, apply: Callable[[NotesInEffect], int], *, write: bool) -> int:
    """Run *apply* on the notes in effect; under the file's lock when it may *write*.

    Two confirmed commands never overwrite each other. A preview reads
    without the lock: the file is replaced atomically, so it never sees half
    a file, and it neither creates the lock nor waits behind a writer.
    """
    if not state_dir.is_dir():
        return _input_error(f"state directory not found: {state_dir}")
    try:
        if not write:
            return apply(_effect(state_dir))
        with bundle_write_lock(notes_path(state_dir)):
            return apply(_effect(state_dir))
    except (RightsHolderNotesError, OSError) as error:
        return _input_error(str(error))


def add_note(state_dir: Path, request: NoteRequest, *, confirmed_by_editor: bool = False) -> int:
    """Preview (exit 3) or, confirmed, add one note (exit 0); 2 on an input error."""
    try:
        text, day = _checked(request, confirmed_by_editor)
    except ValueError as error:
        return _input_error(str(error))

    def apply(effect: NotesInEffect) -> int:
        try:
            group, is_new = _resolve_group(_rules(), effect.notes, request.group, request.new_group)
        except (RightsHolderNotesError, ValueError) as error:
            return _input_error(str(error))
        same = next((n for n in effect.notes if (n.group, n.kind, n.text) == (group, request.kind, text)), None)
        if same is not None:
            return _input_error(f"this note is already in effect as {same.id}")
        identifier = note_id(group, request.kind, day, text, {note.id for note in effect.notes})
        note = Note(identifier, group, request.kind, day, text)
        moved = effect.source == SOURCE_SEED
        payload = {"note": asdict(note), "group_is_new": is_new, "seed_will_be_moved": moved}
        after = [*effect.notes, note]
        _readable(after)
        if not confirmed_by_editor:
            _print({**payload, "confirmation_required": True})
            return 3
        _write(state_dir, after)
        _print({**payload, "confirmation_required": False})
        return 0

    return _locked(state_dir, apply, write=confirmed_by_editor)


def remove_note(state_dir: Path, identifier: str, *, confirmed_by_editor: bool = False) -> int:
    """Preview (exit 3) or, confirmed, remove one note (exit 0); 1 for an unknown id, 2 on an input error."""

    def apply(effect: NotesInEffect) -> int:
        note = next((note for note in effect.notes if note.id == identifier), None)
        if note is None:
            _print({"status": "not_found", "id": identifier})
            return 1
        payload = {"note": asdict(note), "seed_will_be_moved": effect.source == SOURCE_SEED}
        after = [kept for kept in effect.notes if kept.id != identifier]
        _readable(after)
        if not confirmed_by_editor:
            _print({**payload, "confirmation_required": True})
            return 3
        _write(state_dir, after)
        _print({**payload, "confirmation_required": False})
        return 0

    return _locked(state_dir, apply, write=confirmed_by_editor)

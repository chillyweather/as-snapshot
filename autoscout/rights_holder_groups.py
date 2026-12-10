"""The rights-holder groups: which publishers and agencies hold a book's rights (#1257).

The rules file ``configs/rights-holder-groups.json`` is in the repository. Each
group has a ``name``, a ``kind`` (``publisher`` or ``agency``), the names by
which a Candidate's ``publisher`` field names it (``publisher_aliases``:
publishers and imprints), the names by which a free-text Housedb note names it
(``note_aliases``, a stricter list with Russian spellings), the names that
name it only when a note begins with them (``note_lead_aliases``, optional),
and optional editor's notes for what Housedb does not record (``notes``:
``kind`` ``cannot`` or ``works``, an ISO ``date`` and a Russian ``text``).
The notes are only the seed of the editor's notes in effect: once the state
directory holds ``rights-holder-notes.json`` they are ignored
(:mod:`autoscout.rights_holder_notes`, #1259).

``note_lead_aliases`` is for a name that is also an ordinary word or a place
("mit", "chronicle", "oxford"): the editor opens a note with the holder's
name, while the same word inside pasted text is no holder at all.

An alias matches when it appears as whole words in the text, both normalised
with :func:`autoscout.identity.normalize_author_identity`. A text may name
several groups; they are returned in the order of the rules file. A longer
alias wins over a shorter one it contains: a group all of whose matches lie
inside longer matches of other groups is left out, so "Penguin Verlag" names
the German group and not Penguin Random House through "penguin". Groups whose
matches do not overlap in the text all stay. A match of a lead alias at the
start of a note takes part in that rule like any other match.

A malformed file is a :class:`RightsHolderRulesError` with a plain message;
the weekly stage and the renderer report it and go on without the groups.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from autoscout.identity import normalize_author_identity
from autoscout.repository_root import repository_root

SCHEMA_VERSION = 1
RULES_FILENAME = "rights-holder-groups.json"
RULES_RELATIVE_PATH = Path("configs") / RULES_FILENAME
GROUP_KINDS = frozenset({"publisher", "agency"})
NOTE_KINDS = frozenset({"cannot", "works"})
RULES_INVALID = "rights_holder_rules_invalid"
# The longest text of an editor's note, here and in the notes file (#1259).
MAX_TEXT_LENGTH = 1000

_GROUP_KEYS = frozenset({"name", "kind", "publisher_aliases", "note_aliases", "note_lead_aliases", "notes"})
_REQUIRED_GROUP_KEYS = frozenset({"name", "kind", "publisher_aliases", "note_aliases"})
_NOTE_KEYS = frozenset({"kind", "date", "text"})


class RightsHolderRulesError(ValueError):
    """The rules file is missing, unreadable or malformed."""


@dataclass(frozen=True)
class EditorNote:
    kind: str
    date: str
    text: str


@dataclass(frozen=True)
class HolderGroup:
    name: str
    kind: str
    publisher_aliases: tuple[str, ...]
    note_aliases: tuple[str, ...]
    notes: tuple[EditorNote, ...]
    # Names that name the group only at the start of a note.
    note_lead_aliases: tuple[str, ...] = ()


def whole_words(text: str) -> str:
    """*text* normalised and framed by spaces, so an alias is found as whole words with ``f" {alias} " in``."""
    return f" {normalize_author_identity(text)} "


def _occurrences(framed: str, aliases: Sequence[str]) -> list[tuple[int, int]]:
    """Where each of *aliases* occurs in *framed*, a text passed through :func:`whole_words`, as spans."""
    spans: list[tuple[int, int]] = []
    for alias in aliases:
        needle = f" {alias} "
        start = framed.find(needle)
        while start != -1:
            spans.append((start + 1, start + 1 + len(alias)))
            start = framed.find(needle, start + 1)
    return spans


def _lead_occurrences(framed: str, aliases: Sequence[str]) -> list[tuple[int, int]]:
    """The span of each of *aliases* that opens *framed*, as whole words."""
    return [(1, 1 + len(alias)) for alias in aliases if framed.startswith(f" {alias} ")]


def _named_groups(found: list[tuple[HolderGroup, list[tuple[int, int]]]]) -> list[HolderGroup]:
    """The groups of *found* that keep a match not lying inside a longer match of another group."""

    def covered(span: tuple[int, int], own: HolderGroup) -> bool:
        start, end = span
        return any(
            other is not own and other_start <= start and end <= other_end and other_end - other_start > end - start
            for other, spans in found
            for other_start, other_end in spans
        )

    return [group for group, spans in found if not all(covered(span, group) for span in spans)]


@dataclass(frozen=True)
class HolderRules:
    groups: tuple[HolderGroup, ...]

    def groups_for_publisher(self, publisher: Any) -> list[HolderGroup]:
        """The groups a Candidate's ``publisher`` names, in the order of the rules file."""
        if not isinstance(publisher, str) or not publisher.strip():
            return []
        framed = whole_words(publisher)
        found = [(group, _occurrences(framed, group.publisher_aliases)) for group in self.groups]
        return _named_groups([(group, spans) for group, spans in found if spans])

    def groups_in_note(self, note: Any) -> list[HolderGroup]:
        """The groups a free-text Housedb note names, in the order of the rules file."""
        if not isinstance(note, str) or not note.strip():
            return []
        framed = whole_words(note)
        found = [
            (group, _occurrences(framed, group.note_aliases) + _lead_occurrences(framed, group.note_lead_aliases))
            for group in self.groups
        ]
        return _named_groups([(group, spans) for group, spans in found if spans])


def rules_path() -> Path:
    """The rules file of this checkout."""
    return repository_root() / RULES_RELATIVE_PATH


def is_writable_text(value: Any) -> bool:
    """True for a string the review can write: one that encodes as UTF-8 (no unpaired surrogate)."""
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def text_problem(text: Any) -> str | None:
    """Why *text* cannot be an editor's note's text, in the rules file or the notes file (#1259); ``None`` when it can.

    One rule for both, so a seeded note the notes file would refuse is refused
    here from the start and never moved into state.
    """
    if not isinstance(text, str) or not text.strip():
        return "the text must not be blank"
    if not is_writable_text(text):
        return "the text cannot be written as UTF-8"
    if len(text) > MAX_TEXT_LENGTH:
        return f"the text must be at most {MAX_TEXT_LENGTH} characters"
    if text.splitlines() != [text]:
        return "the text must be a single line"
    if text != text.strip():
        return "the text must not start or end with spaces"
    return None


def is_group_name(value: Any) -> bool:
    """True for a group name, in the rules file or the notes file (#1259): one non-blank line, writable as UTF-8, trimmed."""
    return is_writable_text(value) and bool(value.strip()) and value == value.strip() and value.splitlines() == [value]


def _aliases(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise RightsHolderRulesError(f"{where}: must be a list of names")
    aliases: list[str] = []
    for alias in value:
        normalised = normalize_author_identity(alias) if is_writable_text(alias) else ""
        if not normalised:
            raise RightsHolderRulesError(f"{where}: every name must be non-empty text")
        if normalised not in aliases:
            aliases.append(normalised)
    return tuple(aliases)


def is_iso_day(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _notes(value: Any, where: str) -> tuple[EditorNote, ...]:
    if not isinstance(value, list):
        raise RightsHolderRulesError(f"{where}: notes must be a list")
    notes: list[EditorNote] = []
    for position, note in enumerate(value, start=1):
        place = f"{where}, note {position}"
        if not isinstance(note, Mapping) or set(note) != _NOTE_KEYS:
            raise RightsHolderRulesError(f"{place}: must have exactly kind, date and text")
        if not isinstance(note["kind"], str) or note["kind"] not in NOTE_KINDS:
            raise RightsHolderRulesError(f"{place}: kind must be cannot or works")
        if not is_iso_day(note["date"]):
            raise RightsHolderRulesError(f"{place}: date must be a day as YYYY-MM-DD")
        problem = text_problem(note["text"])
        if problem is not None:
            raise RightsHolderRulesError(f"{place}: {problem}")
        notes.append(EditorNote(note["kind"], note["date"], note["text"]))
    return tuple(notes)


def _group(value: Any, position: int) -> HolderGroup:
    where = f"group {position}"
    if not isinstance(value, Mapping) or not _REQUIRED_GROUP_KEYS <= set(value) or not set(value) <= _GROUP_KEYS:
        raise RightsHolderRulesError(
            f"{where}: must have name, kind, publisher_aliases, note_aliases and maybe note_lead_aliases and notes"
        )
    name = value["name"]
    # Checked before the name is quoted in any later message, which the weekly log must be able to write.
    if not is_group_name(name):
        raise RightsHolderRulesError(f"{where}: name must be one line of text without surrounding spaces")
    where = f"group {position} ({name})"
    if not isinstance(value["kind"], str) or value["kind"] not in GROUP_KINDS:
        raise RightsHolderRulesError(f"{where}: kind must be publisher or agency")
    publisher_aliases = _aliases(value["publisher_aliases"], f"{where}, publisher_aliases")
    note_aliases = _aliases(value["note_aliases"], f"{where}, note_aliases")
    note_lead_aliases = _aliases(value.get("note_lead_aliases", []), f"{where}, note_lead_aliases")
    if not publisher_aliases and not note_aliases and not note_lead_aliases:
        raise RightsHolderRulesError(f"{where}: needs at least one alias")
    notes = _notes(value.get("notes", []), where)
    return HolderGroup(name, value["kind"], publisher_aliases, note_aliases, notes, note_lead_aliases=note_lead_aliases)


def parse_rules(document: Any) -> HolderRules:
    """The rules of a parsed rules document; :class:`RightsHolderRulesError` when it is malformed."""
    if not isinstance(document, Mapping) or set(document) != {"schema_version", "groups"}:
        raise RightsHolderRulesError("the file must hold exactly schema_version and groups")
    # A bool is an int in Python, and 1.0 equals 1: only the integer itself is this schema.
    if type(document["schema_version"]) is not int or document["schema_version"] != SCHEMA_VERSION:
        raise RightsHolderRulesError(f"schema_version must be {SCHEMA_VERSION}")
    if not isinstance(document["groups"], list):
        raise RightsHolderRulesError("groups must be a list")
    groups = tuple(_group(value, position) for position, value in enumerate(document["groups"], start=1))
    names = [group.name for group in groups]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise RightsHolderRulesError(f"group names must be unique: {', '.join(duplicates)}")
    # Notes find their group by the normalised name (#1259): two names alike after normalising are one group.
    by_normalised: dict[str, str] = {}
    for name in names:
        first = by_normalised.setdefault(normalize_author_identity(name), name)
        if first != name:
            raise RightsHolderRulesError(f"group names must differ beyond punctuation and case: {first}, {name}")
    return HolderRules(groups)


def load_rules(path: Path | None = None) -> HolderRules:
    """The rules of the file at *path* (default: this checkout's); :class:`RightsHolderRulesError` when unusable."""
    path = rules_path() if path is None else path
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as error:
        raise RightsHolderRulesError("the file is missing") from error
    except (OSError, UnicodeDecodeError) as error:
        raise RightsHolderRulesError("the file cannot be read") from error
    try:
        document = json.loads(text)
    except (ValueError, RecursionError) as error:
        raise RightsHolderRulesError("the file is not valid JSON") from error
    return parse_rules(document)

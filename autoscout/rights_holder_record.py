"""How each rights-holder group has answered Ourhouse since March 2022 (#1257).

Computed by the weekly ``housedb-rights-requests`` stage from the machine-local
cache of Ourhouse's rights requests (:mod:`autoscout.housedb_rights_cache`) and the
rules file (:mod:`autoscout.rights_holder_groups`). Over the cached requests
that are not deleted and were created on or after :data:`SINCE`, a request
counts for every group whose ``note_aliases`` its ``Note`` names:

- **refused** (the requests with status «Проблемы», not a finding that the holder refused): status id 7;
- **answered normally**: status ids :data:`ANSWERED_STATUS_IDS`;
- **deals or offers**: status ids :data:`DEAL_STATUS_IDS`, a subset of the above;

each with the month of the latest ``CreationDate`` among the counted requests.

The result is one file in the run directory, ``rights-holder-track-record.json``:
aggregates per group name and a coverage figure, nothing from any request's
text, no titles and no request ids. It is rewritten only when its content
changes, so a run on unchanged data leaves it untouched. The review reads it
together with the rules file; nothing is stored per Candidate.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

from autoscout.housedb_rights_match import housedb_day
from autoscout.json_io import write_json
from autoscout.rights_holder_groups import RULES_INVALID
from autoscout.rights_holder_groups import RULES_RELATIVE_PATH
from autoscout.rights_holder_groups import HolderRules
from autoscout.rights_holder_groups import RightsHolderRulesError
from autoscout.rights_holder_groups import load_rules

SCHEMA_VERSION = 1
TRACK_RECORD_FILENAME = "rights-holder-track-record.json"
TRACK_RECORD_NOT_WRITTEN = "track_record_not_written"
SINCE = date(2022, 3, 1)

REFUSED_STATUS_IDS = frozenset({"7"})
ANSWERED_STATUS_IDS = frozenset({"4", "5", "6", "8", "9", "10", "12", "13", "15"})
DEAL_STATUS_IDS = frozenset({"8", "9", "12"})

# The three counts of a group and the field of each one's latest month.
COUNTS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("refused", "latest_refused", REFUSED_STATUS_IDS),
    ("answered", "latest_answered", ANSWERED_STATUS_IDS),
    ("deals", "latest_deal", DEAL_STATUS_IDS),
)
GROUP_KEYS = frozenset(key for count, latest, _ in COUNTS for key in (count, latest))
COVERAGE_KEYS = ("undecided", "undecided_with_publisher", "undecided_mapped")
# ASCII digits only: ``\d`` would accept any script's digits, which the card would print as they are.
_MONTH = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_DOCUMENT_KEYS = frozenset({"schema_version", "pulled_at", "since", "groups", "coverage"})


def _empty_group() -> dict[str, Any]:
    group: dict[str, Any] = {}
    for count, latest, _ in COUNTS:
        group[count] = 0
        group[latest] = None
    return group


def _counted_requests(cache: Mapping[str, Any]) -> list[tuple[Mapping[str, Any], str]]:
    """The live requests created on or after :data:`SINCE`, each with the month of its creation."""
    requests = cache.get("requests")
    counted: list[tuple[Mapping[str, Any], str]] = []
    for request in requests if isinstance(requests, list) else []:
        if not isinstance(request, Mapping) or request.get("IsDeleted") is True:
            continue
        created = housedb_day(request.get("CreationDate"))
        if created is None or created < SINCE:
            continue
        counted.append((request, created.isoformat()[:7]))
    return counted


def group_counts(cache: Mapping[str, Any], rules: HolderRules) -> dict[str, dict[str, Any]]:
    """Per group name of the rules file: the three counts and the latest month of each."""
    groups = {group.name: _empty_group() for group in rules.groups}
    for request, month in _counted_requests(cache):
        status_id = str(request.get("LawRequestStatusId") or "")
        for group in rules.groups_in_note(request.get("Note")):
            record = groups[group.name]
            for count, latest, status_ids in COUNTS:
                if status_id in status_ids:
                    record[count] += 1
                    record[latest] = max(month, record[latest] or month)
    return groups


def coverage(history: Sequence[Mapping[str, Any]], rules: HolderRules) -> dict[str, int]:
    """How many undecided Candidates have a publisher, and how many of those map to at least one group."""
    undecided = [
        record
        for record in history
        if isinstance(record, Mapping) and not str(record.get("editor_status", "") or "").strip()
    ]
    # Only a non-blank string is a publisher: a list or a number is no name, whatever it would print as.
    with_publisher = [
        record["publisher"].strip()
        for record in undecided
        if isinstance(record.get("publisher"), str) and record["publisher"].strip()
    ]
    return {
        "undecided": len(undecided),
        "undecided_with_publisher": len(with_publisher),
        "undecided_mapped": sum(1 for publisher in with_publisher if rules.groups_for_publisher(publisher)),
    }


def build_track_record(
    cache: Mapping[str, Any], rules: HolderRules, history: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """The content of ``rights-holder-track-record.json``."""
    return {
        "schema_version": SCHEMA_VERSION,
        "pulled_at": str(cache.get("pulled_at", "")),
        "since": SINCE.isoformat(),
        "groups": group_counts(cache, rules),
        "coverage": coverage(history, rules),
    }


def _read_json(path: Path) -> Any:
    """The parsed file, or ``None`` when it is missing, unreadable, not JSON or nested too deeply to parse."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None


def write_track_record(output_dir: Path, track_record: Mapping[str, Any]) -> bool:
    """Write the file unless a valid file with the same content is there; True when it was written.

    Equality alone is not enough: ``True == 1`` and ``6.0 == 6``, so a file the
    reader refuses could compare equal and never be repaired.
    """
    path = output_dir / TRACK_RECORD_FILENAME
    existing = _read_json(path)
    if validate_track_record(existing) and existing == track_record:
        return False
    write_json(path, dict(track_record))
    return True


def _rules_failure(error: RightsHolderRulesError) -> dict[str, Any]:
    return {
        "status": "failed",
        "reason": RULES_INVALID,
        "rules_file": RULES_RELATIVE_PATH.as_posix(),
        "error": str(error),
    }


def rules_check(rules_file: Path | None = None) -> dict[str, Any] | None:
    """What the stage logs when the rules file is unusable, without a cache; ``None`` when it loads.

    Offline and cheap: it loads the rules file and nothing else. The editor's
    notes need no cache, so an unusable file is worth naming even when the
    track record cannot be computed.
    """
    try:
        load_rules(rules_file)
    except RightsHolderRulesError as error:
        return _rules_failure(error)
    return None


def update_track_record(
    output_dir: Path, cache: Mapping[str, Any], history: Sequence[Mapping[str, Any]], rules_file: Path | None = None
) -> dict[str, Any]:
    """Compute the track record and write it when it changed; return what the stage logs.

    A malformed rules file writes nothing, leaves the existing file as it is,
    and is reported by the rules file's name with the reason it is unusable.
    """
    try:
        rules = load_rules(rules_file)
    except RightsHolderRulesError as error:
        return _rules_failure(error)
    track_record = build_track_record(cache, rules, history)
    try:
        written = write_track_record(output_dir, track_record)
    except (OSError, ValueError):  # ValueError: text the file cannot hold (UnicodeEncodeError)
        return {"status": "failed", "reason": TRACK_RECORD_NOT_WRITTEN}
    return {"status": "written" if written else "unchanged", "groups": len(rules.groups), **track_record["coverage"]}


# --- Reading it back, for the review ----------------------------------------------


def _count(value: Any) -> bool:
    """A real non-negative integer: a bool is an int in Python and is no count."""
    return type(value) is int and value >= 0


def _day(value: Any) -> bool:
    """A string that starts with a valid YYYY-MM-DD day, which the card prints from its first ten characters."""
    return isinstance(value, str) and _DAY.match(value) is not None and housedb_day(value) is not None


def _writable_name(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_group(value: Any) -> bool:
    if not isinstance(value, Mapping) or set(value) != GROUP_KEYS:
        return False
    for count, latest, _ in COUNTS:
        number, month = value[count], value[latest]
        if not _count(number) or (month is None) != (number == 0):
            return False
        if month is not None and not (isinstance(month, str) and _MONTH.fullmatch(month)):
            return False
    # Deals and offers are a part of the requests answered normally: never more, never later.
    if value["deals"] > value["answered"]:
        return False
    return value["latest_deal"] is None or value["latest_deal"] <= value["latest_answered"]


def validate_track_record(document: Any) -> bool:
    """True when *document* is a complete track-record file of this schema, every value of the form the card reads."""
    if not isinstance(document, Mapping) or set(document) != _DOCUMENT_KEYS:
        return False
    if type(document["schema_version"]) is not int or document["schema_version"] != SCHEMA_VERSION:
        return False
    since = document["since"]
    if not _day(document["pulled_at"]) or not (isinstance(since, str) and _DAY.fullmatch(since) and _day(since)):
        return False
    groups, figures = document["groups"], document["coverage"]
    if not isinstance(groups, Mapping):
        return False
    if not all(_writable_name(name) and _valid_group(value) for name, value in groups.items()):
        return False
    return (
        isinstance(figures, Mapping)
        and set(figures) == set(COVERAGE_KEYS)
        and all(_count(figures[key]) for key in COVERAGE_KEYS)
    )


def read_track_record(output_dir: Path) -> dict[str, Any] | None:
    """The run directory's track record, or ``None`` when it is missing or malformed."""
    document = _read_json(output_dir / TRACK_RECORD_FILENAME)
    return document if validate_track_record(document) else None

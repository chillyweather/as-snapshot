"""The weekly stage that writes the Amazon List Mark (#1322, parent #1317, ADR 0026).

It makes no network request and never starts or waits for a list pass: it
opens the machine's Amazon list history read-only
(:meth:`~autoscout.amazon_list_history.AmazonListHistory.read_only`), looks
every undecided Scouting Candidate of Candidate History that carries an
ISBN-13 or ISBN-10 in its own ``isbn`` field up by that ISBN
(:meth:`~autoscout.amazon_list_history.AmazonListHistory.book`), and keeps
the learned field ``amazon_lists`` through the learned-field envelope.

The mark holds one entry for each marketplace, ordered by marketplace name.
An entry is updated from the history's answer for its marketplace when that
answer has positions, the book being in the newest snapshot of a list of
that marketplace; otherwise the stored entry stays as it is, dates included.
Updating one marketplace's entry never touches another's. The update goes
list by list (:func:`merged_entry`) and never moves the mark backwards, so a
history rebuilt with fewer lists, or restored from an older copy, drops no
position and rolls no date or rank back. A list missing its snapshot since
its due date answers from its older newest snapshot, so its position stays
what it was. A candidate without an ISBN, or on no stored list, gets no
mark, and no mark is ever erased.

The mark states what the page showed. Nothing reads it for order, tabs,
visibility, priority or scores.

All reads of the history are one read transaction
(:meth:`~autoscout.amazon_list_history.AmazonListHistory.reading`), so the
lists, the marks and the counts describe one state of it. A history that
cannot be read skips the stage; the marks Candidate History already holds
are still projected onto the snapshot rows, and Candidate History is not
changed. The report directory's lock is taken only around the write; a lock
another writer holds skips the stage before anything is written.

The stage writes ``amazon-lists.json`` in the run directory: the configured
lists with a snapshot since their due date and the missing ones with reason
codes, each named with its marketplace, the lists due on the run's date
(``due_today``), and counts. Never a title.
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

from autoscout.amazon_list_history import FAILED
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import HistoryError
from autoscout.amazon_list_history import MarketplaceAnswer
from autoscout.amazon_list_history import history_path
from autoscout.amazon_list_pass import AmazonListsConfigError
from autoscout.amazon_list_pass import PassSettings
from autoscout.amazon_list_pass import load_settings
from autoscout.isbn_completion import isbn13
from autoscout.json_io import write_json
from autoscout.learned_field_completion import SCOPE_UNDECIDED
from autoscout.learned_field_completion import LearnedFieldSpec
from autoscout.learned_field_completion import load_aliases
from autoscout.learned_field_completion import persist_learned_fields
from autoscout.learned_field_completion import project_fields
from autoscout.learned_field_completion import read_history
from autoscout.learned_field_completion import seal_finalization
from autoscout.learned_field_completion import select_records
from autoscout.repository_root import repository_root
from autoscout.state_store import StateStore
from autoscout.state_store import open_state_store
from autoscout.weekly_report import WeeklyReportTransactionInProgress

STAGE_NAME = "amazon-lists"
REPORT_FILENAME = "amazon-lists.json"
_SEAL_PENDING_FILENAME = ".amazon-lists-seal-pending.json"
AMAZON_LISTS_FIELD = "amazon_lists"
LEARNED_FIELDS = (AMAZON_LISTS_FIELD,)
CONFIG_RELATIVE_PATH = Path("configs") / "amazon-best-sellers.json"

STATUS_OK = "ok"
STATUS_SKIPPED = "skipped"
STATUS_INPUT_FAILED = "input_failed"
STATUS_FAILED = "failed"
REASON_INVALID_HISTORY = "invalid_candidate_history"
# The report directory's lock is held by another writer (a render, a feedback step): nothing is written.
REASON_REPORT_BUSY = "weekly_report_transaction_in_progress"
# A missing list no recorded pass tried since its due date.
LIST_NOT_READ = "amazon_list_not_read"

_KINDS = ("print", "other")
# The learned record's key for the newest snapshot date of each list of the updated marketplaces.
# Only the merge reads it; it is never stored.
_NEWEST_SNAPSHOTS = "newest_snapshots"


# --- The mark -------------------------------------------------------------------------------


def mark_entry(answer: MarketplaceAnswer) -> dict[str, Any]:
    """One marketplace's entry of the mark, from the history's answer; the answer has positions.

    ``identifier`` is the identifier the book holds at its best rank of the
    marketplace, the first list by ``list_id`` on a tie: a print book listed
    under two identifiers is one book, and its best position names it. Each
    position keeps its own identifier.
    """
    best = min(answer.positions, key=lambda position: (position.rank, position.list_id))
    return {
        "marketplace": answer.marketplace,
        "identifier": best.identifier,
        "rating": answer.rating,
        "ratings_count": answer.ratings_count,
        "rating_date": answer.rating_date.isoformat() if answer.rating_date else None,
        "last_seen": answer.last_seen.isoformat(),
        "positions": [position.as_dict() for position in answer.positions],
    }


def _entries(value: Any) -> list[dict[str, Any]]:
    """The well-formed entries of a stored mark, one a marketplace; anything else is no entry."""
    if not isinstance(value, list):
        return []
    entries: dict[str, dict[str, Any]] = {}
    for entry in value:
        if isinstance(entry, Mapping) and isinstance(entry.get("marketplace"), str) and entry["marketplace"]:
            entries.setdefault(entry["marketplace"], dict(entry))
    return [entries[name] for name in sorted(entries)]


def amazon_lists_of(record: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """The record's Amazon List Mark, its entries by marketplace name; ``None`` without one."""
    return _entries(record.get(AMAZON_LISTS_FIELD)) or None


def _day(value: Any) -> str:
    """A stored ISO date as it is, for comparison; anything else is older than every date."""
    return value if isinstance(value, str) else ""


def _rank_key(position: Mapping[str, Any]) -> tuple[int, str]:
    rank = position.get("rank")
    return (rank if isinstance(rank, int) and not isinstance(rank, bool) else 1 << 62, str(position.get("list_id")))


def merged_entry(
    stored: Mapping[str, Any] | None, update: Mapping[str, Any], newest: Mapping[str, str]
) -> dict[str, Any]:
    """One marketplace's entry: the *stored* entry updated, list by list, from the history's *update*.

    *newest* holds the date of the newest snapshot of each list of the
    marketplace the history holds. The mark never moves backwards:

    - a stored position of list L is replaced by L's new position when that
      position is not older than the stored one;
    - it is removed only when L has a snapshot newer than the stored
      position's date and without the book (the book dropped off L);
    - otherwise (L has no snapshot that new, or the history holds no L) it is kept;
    - a new position of a list the entry does not hold is added.

    The rating, its count and date are replaced only by an update that
    carries a rating (a rating or a count) dated no earlier than the stored
    one; a newer card without a rating keeps the stored three. ``last_seen``
    never moves backwards; the
    ``identifier`` is the one of the merged positions' best rank, the first
    list by ``list_id`` on a tie.
    """
    if stored is None:
        return copy.deepcopy(dict(update))
    positions: dict[str, dict[str, Any]] = {}
    stored_positions = stored.get("positions")
    for position in stored_positions if isinstance(stored_positions, list) else []:
        if isinstance(position, Mapping) and isinstance(position.get("list_id"), str):
            positions.setdefault(position["list_id"], dict(position))
    fresh = {str(position["list_id"]): position for position in update["positions"]}
    for list_id in list(positions):
        if list_id not in fresh and _day(newest.get(list_id)) > _day(positions[list_id].get("snapshot_date")):
            del positions[list_id]
    for list_id, position in fresh.items():
        kept = positions.get(list_id)
        if kept is None or _day(position["snapshot_date"]) >= _day(kept.get("snapshot_date")):
            positions[list_id] = copy.deepcopy(dict(position))
    ordered = [positions[list_id] for list_id in sorted(positions)]
    best = min(ordered, key=_rank_key)
    carries_rating = update.get("rating") is not None or update.get("ratings_count") is not None
    newer_rating = (
        carries_rating
        and update.get("rating_date") is not None
        and _day(update.get("rating_date")) >= _day(stored.get("rating_date"))
    )
    rated = update if newer_rating else stored
    return {
        "marketplace": update["marketplace"],
        "identifier": best.get("identifier"),
        "rating": rated.get("rating"),
        "ratings_count": rated.get("ratings_count"),
        "rating_date": rated.get("rating_date"),
        "last_seen": max(_day(update["last_seen"]), _day(stored.get("last_seen"))),
        "positions": ordered,
    }


def merged_mark(
    current: Any, updates: Sequence[Mapping[str, Any]], newest: Mapping[str, Mapping[str, str]]
) -> list[dict[str, Any]]:
    """*current*'s entries with the marketplaces of *updates* merged in (:func:`merged_entry`) or added.

    *newest* holds, by marketplace, the newest snapshot date of each list.
    A marketplace absent from *updates* keeps its entry unchanged.
    """
    entries = {entry["marketplace"]: entry for entry in _entries(current)}
    for update in updates:
        name = str(update["marketplace"])
        entries[name] = merged_entry(entries.get(name), update, newest.get(name, {}))
    return [entries[name] for name in sorted(entries)]


def _merge_record(fresh: dict[str, Any], source: Mapping[str, Any]) -> None:
    """Apply the stage's updated entries to the fresh history record; the other marketplaces' entries stay."""
    updates = source.get(AMAZON_LISTS_FIELD)
    if not isinstance(updates, list) or not updates:
        return
    newest = source.get(_NEWEST_SNAPSHOTS)
    merged = merged_mark(fresh.get(AMAZON_LISTS_FIELD), updates, newest if isinstance(newest, Mapping) else {})
    if fresh.get(AMAZON_LISTS_FIELD) != merged:
        fresh[AMAZON_LISTS_FIELD] = merged


def _copy_to_row(history_record: Mapping[str, Any], row: dict[str, Any]) -> bool:
    """Make a snapshot row hold the mark history holds; True when the row changed."""
    value = amazon_lists_of(history_record)
    if row.get(AMAZON_LISTS_FIELD) == value or (value is None and AMAZON_LISTS_FIELD not in row):
        return False
    if value is None:
        row.pop(AMAZON_LISTS_FIELD, None)
    else:
        row[AMAZON_LISTS_FIELD] = copy.deepcopy(value)
    return True


def _never_filled(_record: Mapping[str, Any]) -> bool:
    # This stage is the only writer of the field and decides every record it touched.
    return False


# The envelope's seal step, kept as this module's own name, as the other learned-field stages do.
_seal_finalization = seal_finalization

_LEARNED_FIELD_SPEC = LearnedFieldSpec(
    fields=LEARNED_FIELDS,
    already_filled=_never_filled,
    copy_to_row=_copy_to_row,
    report_filename=REPORT_FILENAME,
    seal_pending_filename=_SEAL_PENDING_FILENAME,
    label="Amazon List Marks",
    project=lambda history, rows, aliases: project_amazon_list_marks(history, rows, aliases),
    seal=lambda output_dir, store: _seal_finalization(output_dir, store),
    merge_record=_merge_record,
)


def project_amazon_list_marks(
    history: Sequence[dict[str, Any]], rows: Sequence[Mapping[str, Any]], aliases: Mapping[str, Any] | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Make snapshot rows hold the marks history holds; return the rows and how many changed."""
    return project_fields(history, rows, aliases, _LEARNED_FIELD_SPEC)


# --- What the stage decides -----------------------------------------------------------------


def decide(
    records: Sequence[Mapping[str, Any]],
    answers: Mapping[str, Sequence[MarketplaceAnswer]],
    newest: Mapping[str, Mapping[str, date]],
) -> tuple[list[dict[str, Any]], set[str], dict[str, Any]]:
    """The updated entries of each record whose mark changes, their identity keys, and the counts.

    *answers* holds the history's answer for each ISBN-13 of *records*, and
    *newest* the newest snapshot date of each list, by marketplace; all were
    read in one read transaction. A record is found when the answer for some
    marketplace has a position. Its learned value is the entries of those
    marketplaces only, with those marketplaces' newest snapshot dates; the
    envelope merges them into the record's mark (:func:`merged_mark`).
    """
    learned: list[dict[str, Any]] = []
    touched: set[str] = set()
    counts: dict[str, Any] = {
        "candidates_checked": 0,
        "candidates_with_isbn": 0,
        "candidates_found": 0,
        "marks_set": 0,
        "marks_changed": 0,
    }
    found_by_marketplace: dict[str, int] = {}
    for record in records:
        counts["candidates_checked"] += 1
        isbn = isbn13(record.get("isbn"))
        if not isbn:
            continue
        counts["candidates_with_isbn"] += 1
        updates = [mark_entry(answer) for answer in answers.get(isbn, ()) if answer.positions]
        if not updates:
            continue
        counts["candidates_found"] += 1
        for entry in updates:
            found_by_marketplace[entry["marketplace"]] = found_by_marketplace.get(entry["marketplace"], 0) + 1
        key = str(record.get("identity_key", "") or "")
        dates = {
            entry["marketplace"]: {
                list_id: day.isoformat() for list_id, day in newest.get(entry["marketplace"], {}).items()
            }
            for entry in updates
        }
        current = record.get(AMAZON_LISTS_FIELD)
        if not key or merged_mark(current, updates, dates) == current:
            continue
        counts["marks_changed" if amazon_lists_of(record) else "marks_set"] += 1
        learned.append({"identity_key": key, AMAZON_LISTS_FIELD: updates, _NEWEST_SNAPSHOTS: dates})
        touched.add(key)
    counts["found_by_marketplace"] = dict(sorted(found_by_marketplace.items()))
    return learned, touched, counts


def list_report(settings: PassSettings, history: AmazonListHistory, today: date) -> dict[str, list[dict[str, Any]]]:
    """The configured lists with a snapshot since their due date, and the missing ones with a reason code.

    A missing list carries the reason code of the newest pass that failed it
    since its due date, else ``amazon_list_not_read``: no pass tried it, or
    one still runs.
    """
    current: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    for listing in settings.lists:
        due = listing.due_date(today)
        status = history.list_status(listing.marketplace, listing.list_id)
        named = {"marketplace": listing.marketplace, "list_id": listing.list_id}
        newest = status.last_good_snapshot
        if newest is not None and newest >= due:
            current.append({**named, "snapshot_date": newest.isoformat()})
            continue
        failed_since_due = (
            status.last_outcome == FAILED and status.last_outcome_date is not None and status.last_outcome_date >= due
        )
        missing.append(
            {
                **named,
                "due_date": due.isoformat(),
                "reason_code": status.last_reason_code if failed_since_due else LIST_NOT_READ,
                "last_good_snapshot": newest.isoformat() if newest else None,
            }
        )
    return {"current": current, "missing": missing}


def _marketplaces(
    settings: PassSettings | None, kinds: Mapping[str, Mapping[str, int]], found: Mapping[str, int]
) -> dict[str, dict[str, Any]]:
    names = set(kinds) | set(found) | (set(settings.marketplaces) if settings is not None else set())
    return {
        name: {
            "candidates_found": found.get(name, 0),
            "stored_positions": {kind: int(kinds.get(name, {}).get(kind, 0)) for kind in _KINDS},
        }
        for name in sorted(names)
    }


# --- The stage ------------------------------------------------------------------------------


def run_amazon_list_marks(
    output_dir: Path,
    state_dir: Path,
    *,
    effective_date: str,
    history_file: Path,
    config_file: Path,
    state_store: StateStore | None = None,
    publish_lock: Callable[[], Any] | None = None,
    open_history: Callable[[Path], Any] = AmazonListHistory.read_only,
) -> dict[str, Any]:
    """Look the undecided Candidates up in the history and persist their marks; write the run artifact.

    A history that cannot be opened read-only or read (missing, refused, of
    another schema, locked, unusable) skips the stage with its reason code:
    Candidate History is not changed, and the marks it holds are still
    projected onto the snapshot rows; an unreadable list configuration then
    adds its own reason code (``config_reason_code``). An unreadable list
    configuration leaves the lists out of the artifact, with its reason code,
    and the marks are still written. Every read happens before the first write.

    ``publish_lock`` (the weekly run's report transaction) is taken only
    around the write. When another writer holds it, the stage is skipped
    with ``weekly_report_transaction_in_progress`` and nothing is written to
    state. A failure inside it is caught there, so the transaction closes
    and the run goes on.

    ``open_history`` opens the history read-only; a Run Tape keeps its reads
    there, and a Night Replay answers them from the tape (#1368).
    """
    store = state_store if state_store is not None else open_state_store(state_dir)
    candidates = read_history(store)
    if candidates is None:
        result: dict[str, Any] = {"status": STATUS_INPUT_FAILED, "reason_code": REASON_INVALID_HISTORY}
        _write_report(output_dir, effective_date, result)
        return result
    settings: PassSettings | None
    lists: dict[str, Any]
    config_reason = ""
    try:
        settings = load_settings(config_file)
    except AmazonListsConfigError as exc:
        settings, config_reason = None, exc.reason_code
    # The lists configured for the run's weekday, whatever the history holds: the failure streaks count an
    # attempt only on such a date (#1324).
    due_today = (
        [
            {"marketplace": listing.marketplace, "list_id": listing.list_id}
            for listing in settings.lists
            if listing.weekday == date.fromisoformat(effective_date).weekday()
        ]
        if settings is not None
        else []
    )
    selected = select_records(candidates, SCOPE_UNDECIDED, [], load_aliases(store))
    isbns = sorted({isbn for isbn in (isbn13(record.get("isbn")) for record in selected) if isbn})
    try:
        history = open_history(history_file)
        # One read transaction: the lists, the answers, the newest dates and the counts describe one state.
        with history.reading():
            lists = (
                list_report(settings, history, date.fromisoformat(effective_date))
                if settings is not None
                else {"reason_code": config_reason}
            )
            newest = history.newest_snapshot_dates()
            answers = {isbn: history.book(isbn) for isbn in isbns}
            kinds = history.newest_position_kinds()
    except HistoryError as exc:
        # Nothing is learned, and the marks Candidate History holds stay on the snapshot rows.
        result = {"status": STATUS_SKIPPED, "reason_code": exc.reason_code, "due_today": due_today}
        if config_reason:
            # Both reasons: the reporting fails every date on a configuration that cannot be read (#1324).
            result["config_reason_code"] = config_reason
        return _persist(output_dir, store, [], set(), result, effective_date, publish_lock)
    learned, touched, counts = decide(selected, answers, newest)
    found = counts.pop("found_by_marketplace")
    result = {
        "status": STATUS_OK,
        "lists": lists,
        "due_today": due_today,
        **counts,
        "marketplaces": _marketplaces(settings, kinds, found),
    }
    return _persist(output_dir, store, learned, touched, result, effective_date, publish_lock)


def _persist(
    output_dir: Path,
    store: StateStore,
    learned: list[dict[str, Any]],
    touched: set[str],
    result: dict[str, Any],
    effective_date: str,
    publish_lock: Callable[[], Any] | None,
) -> dict[str, Any]:
    """Write the learned marks through the envelope, then the run artifact; returns the stage's result."""
    failures: list[Exception] = []

    @contextlib.contextmanager
    def guarded() -> Iterator[None]:
        # A refused lock raises here, before anything is written; a failure inside is kept,
        # so the report transaction closes without its marker and the run goes on.
        with publish_lock() if publish_lock is not None else contextlib.nullcontext():
            try:
                yield
            except Exception as exc:
                failures.append(exc)

    try:
        persist_learned_fields(
            output_dir,
            store,
            spec=_LEARNED_FIELD_SPEC,
            selected=learned,
            touched=touched,
            changed=bool(touched),
            result=result,
            effective_date=effective_date,
            publish_lock=guarded,
            # The run artifact is a diagnostic: written below, once the marks are saved and the lock is released.
            write_report=False,
        )
    except WeeklyReportTransactionInProgress:
        result = {"status": STATUS_SKIPPED, "reason_code": REASON_REPORT_BUSY}
    if failures:
        result = {"status": STATUS_FAILED, "exception_type": type(failures[0]).__name__}
    _write_report(output_dir, effective_date, result)
    return result


def _write_report(output_dir: Path, effective_date: str, result: dict[str, Any]) -> None:
    """The run artifact; a failure to write it is named in *result*, never raised (it is a diagnostic)."""
    try:
        write_json(output_dir / REPORT_FILENAME, {"date": effective_date, **result})
    except OSError:
        result["report_file"] = "not_written"


def default_config_file() -> Path:
    """The list configuration of this checkout, the one the list pass reads."""
    return repository_root() / CONFIG_RELATIVE_PATH


class ProductionAmazonListStage:
    """The weekly stage: the history file of this machine and the checkout's list configuration, read when it runs."""

    def __init__(
        self,
        history_file: Callable[[], Path] = history_path,
        config_file: Callable[[], Path] = default_config_file,
    ) -> None:
        self._history_file = history_file
        self._config_file = config_file

    def complete(
        self,
        output_dir: Path,
        state_dir: Path,
        *,
        effective_date: str,
        state_store: StateStore | None = None,
        publish_lock: Callable[[], Any] | None = None,
        open_history: Callable[[Path], Any] = AmazonListHistory.read_only,
    ) -> dict[str, Any]:
        return run_amazon_list_marks(
            output_dir,
            state_dir,
            effective_date=effective_date,
            history_file=self._history_file(),
            config_file=self._config_file(),
            state_store=state_store,
            publish_lock=publish_lock,
            open_history=open_history,
        )

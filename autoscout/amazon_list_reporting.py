"""What the weekly completion, the morning report and the doctor say about the Amazon lists (#1324, parent #1317).

Three readers, each of what is already recorded; none starts or waits for a
list pass, and the history is opened only read-only
(:meth:`~autoscout.amazon_list_history.AmazonListHistory.read_only`), so
nothing here creates the file.

- The weekly completion names «Amazon Best Sellers» among source problems
  (:func:`weekly_problem`) when the weekly stage's result has a configured list
  missing, no snapshot since its due date, or could not tell: a history that
  cannot be read, missing included, counts every configured list as missing,
  and so does a list configuration that cannot be read. A pass still running
  when the stage reads the history has stored only what it finished; the rest
  is missing. Only the name reaches the editor; the codes stay in ``reason``.
  The problem is ``failed`` when the run's date had a collection that failed
  (a list due that date missing, a history or configuration that cannot be
  read), and ``skipped`` otherwise. For the failure streaks
  (:func:`streak_attempt`) the run's date counts on its own: a date with
  lists due is a collection attempt, collected when every list due that date
  is current, even while a list of an earlier date is still named; an idle
  day keeps the count. A configuration that cannot be read fails every date.
- The morning report states the night's pass (:func:`night_pass`), the newest
  pass recorded on the run's date, only when lists are configured for that
  weekday. After a refusal in any pass of that date it says not to rerun by
  hand that day (:func:`refused_tonight`); other failures name the manual
  pass with the lists to catch up (:func:`catch_up_command`).
- The doctor shows the last pass and, for each configured list, its last good
  snapshot and its last failure (:func:`doctor_fact`, :func:`doctor_lines`). A
  missing history file is named, as information.
"""

from __future__ import annotations

import shlex
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

from autoscout.amazon_list_history import HISTORY_FILENAME
from autoscout.amazon_list_history import LOCATION_REFUSED
from autoscout.amazon_list_history import MISSING
from autoscout.amazon_list_history import SCHEMA_UNKNOWN
from autoscout.amazon_list_history import STORED
from autoscout.amazon_list_history import UNUSABLE
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import HistoryError
from autoscout.amazon_list_page import REFUSED
from autoscout.amazon_list_pass import AmazonListsConfigError
from autoscout.amazon_list_pass import ListConfig
from autoscout.amazon_list_pass import PassSettings
from autoscout.amazon_list_pass import load_settings
from autoscout.amazon_list_stage import LIST_NOT_READ

# The name the weekly completion gives the Amazon lists among the sources with problems.
SOURCE_NAME = "Amazon Best Sellers"
# The stage was skipped because the history could not be read: no list is known to be current.
_HISTORY_REASONS = frozenset({MISSING, UNUSABLE, SCHEMA_UNKNOWN, LOCATION_REFUSED})
_STREAK_FALLBACK = "amazon_lists_missing"
# A run on a date with no list due, or with only an earlier date's list missing, made no collection attempt:
# the lists are named, and the streak keeps its count (``source_failure_streaks.DELIBERATE_SKIP_CODES``).
NO_PASS_DUE = "amazon_no_pass_due"
# The manual pass that catches up a night's lists, each named with ``--list``.
MANUAL_PASS = "./scripts/collect-amazon-lists"


# --- The weekly completion ------------------------------------------------------------------


def _key(item: Mapping[str, Any]) -> tuple[str, str]:
    return str(item.get("marketplace", "")), str(item.get("list_id", ""))


def _entries(value: Any) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _config_reason(result: Mapping[str, Any]) -> str:
    """The reason code of a list configuration that cannot be read; empty when it was read.

    The stage keeps it in ``lists`` when the history was read, and in
    ``config_reason_code`` beside the history's reason when it was not.
    """
    lists = result.get("lists")
    if isinstance(lists, Mapping) and lists.get("reason_code"):
        return str(lists["reason_code"])
    return str(result.get("config_reason_code") or "")


def _missing_reason(result: Mapping[str, Any]) -> tuple[str, str] | None:
    """The first reason code of a missing list and the operator's reason; ``None`` when no list is missing.

    A configuration that cannot be read comes first, whether or not the
    history was read. A result that says nothing about the lists (a busy
    report directory, a stage failure, unreadable Candidate History) is
    ``None`` too.
    """
    status, code = result.get("status"), str(result.get("reason_code") or "")
    config_code = _config_reason(result)
    if status == "skipped" and code in _HISTORY_REASONS:
        reason = f"the Amazon list history cannot be read ({code}); every configured list counts as missing"
        if config_code:
            return config_code, f"the Amazon list configuration cannot be read ({config_code}), and {reason}"
        return code, reason
    lists = result.get("lists")
    if status != "ok" or not isinstance(lists, Mapping):
        return None
    if config_code:
        return config_code, f"the Amazon list configuration cannot be read ({config_code})"
    missing = _entries(lists.get("missing"))
    if not missing:
        return None
    total = len(missing) + len(_entries(lists.get("current")))
    codes = sorted({str(item.get("reason_code") or "") for item in missing} - {""})
    named = ", ".join(str(item.get("list_id", "")) for item in missing)
    reason = (
        f"{len(missing)} of {total} Amazon lists have no snapshot since their due date: {named} ({', '.join(codes)})"
    )
    return (codes[0] if codes else _STREAK_FALLBACK), reason


def _failure_of_the_date(result: Mapping[str, Any], first_code: str) -> str | None:
    """The reason code when the run's date had a collection that failed; ``None`` when it had none to fail.

    The date failed when a list due on it (the stage's ``due_today``) is
    missing or the history cannot be read. A configuration that cannot be
    read tells no weekday, and the scheduled pass fails on it too, so every
    date fails with its code, whether or not the history was read. A list
    missing since an earlier date fails no later date.
    """
    if _config_reason(result):
        return first_code
    due = {_key(item) for item in _entries(result.get("due_today"))}
    if not due:
        return None
    if result.get("status") == "skipped":
        return first_code
    lists = result.get("lists")
    missing = _entries(lists.get("missing")) if isinstance(lists, Mapping) else []
    codes = sorted(str(item.get("reason_code") or "") for item in missing if _key(item) in due)
    return codes[0] if codes else None


def weekly_problem(result: Mapping[str, Any]) -> dict[str, str] | None:
    """The weekly completion's named problem when a configured list is missing; ``None`` otherwise.

    ``failed`` when the run's date had a collection that failed, otherwise
    ``skipped``: the lists are still missing, and no pass was due to bring
    them. The editor sees the source's name alone; the reason, for the
    operator's log, carries list identifiers and codes.
    """
    missing = _missing_reason(result)
    if missing is None:
        return None
    status = "skipped" if _failure_of_the_date(result, missing[0]) is None else "failed"
    return {"source_name": SOURCE_NAME, "status": status, "reason": missing[1]}


def streak_attempt(result: Mapping[str, Any]) -> dict[str, Any] | None:
    """The lists as one source record for the failure streaks; ``None`` when the run neither tried nor names them.

    The run's date counts on its own. A date with lists due is a collection
    attempt: failed when :func:`_failure_of_the_date` says so, collected when
    every list due that date is current, even while a list of an earlier date
    is still missing (it is still named). A run that names the lists on a date
    with none due records a deliberate skip (``amazon_no_pass_due``), no
    attempt, so an idle day keeps the count; a configuration that cannot be
    read fails every date (``docs/cli-reference.md``, "Failure streaks per
    source").
    """
    from autoscout.housedb_precollection import streak_token

    missing = _missing_reason(result)
    failure = None if missing is None else _failure_of_the_date(result, missing[0])
    if failure is not None:
        token = streak_token(failure, _STREAK_FALLBACK)
        return {"source_name": SOURCE_NAME, "status": "failed", "debug_metadata": {"safe_failure_status": token}}
    if _entries(result.get("due_today")) and result.get("status") == "ok" and isinstance(result.get("lists"), Mapping):
        return {"source_name": SOURCE_NAME, "status": "collected"}
    if missing is not None:
        return {"source_name": SOURCE_NAME, "status": "skipped", "debug_metadata": {"safe_failure_status": NO_PASS_DUE}}
    return None


# --- The morning report ---------------------------------------------------------------------

NIGHT_STORED = "stored"
NIGHT_PARTIAL = "partial"
NIGHT_FAILED = "failed"
NIGHT_STARTED = "started"
NIGHT_NOT_RUN = "not_run"
NIGHT_UNKNOWN = "unknown"
NIGHT_HISTORY_MISSING = "history_missing"
NIGHT_HISTORY_UNREADABLE = "history_unreadable"
NIGHT_CONFIG_UNREADABLE = "config_unreadable"


def _names(settings: PassSettings) -> dict[tuple[str, str], str]:
    return {(listing.marketplace, listing.list_id): listing.display_name for listing in settings.lists}


def night_pass(run_date: date, *, history_file: Path, config_file: Path) -> dict[str, Any] | None:
    """The night's pass for the morning report; ``None`` when no list is configured for the run's weekday.

    The night's pass is the newest pass recorded on *run_date*; ``refused``
    says whether any pass recorded on that date, not only the newest, failed
    a list as ``amazon_refused``. ``status`` is
    ``stored`` (every list it recorded was stored), ``partial``, ``failed``
    (none stored), ``started`` (no end recorded: it runs or died),
    ``not_run`` (no pass recorded on the date), or a status naming a history
    or configuration that cannot be read. ``stored`` counts the stored lists
    and ``failed`` names each list not stored (``name``, ``list_id``) with its
    reason code; ``catch_up`` holds the identifiers of the night's lists not
    stored, every list of the night when no pass ran: a list of another
    weekday the pass failed is named in ``failed`` but not caught up. A list of
    the night that the ended pass recorded no outcome for, and that has no
    snapshot dated *run_date* (a later one does not count), is not stored
    (``amazon_list_not_read``): the pass stopped before it. Never raises.
    """
    try:
        settings = load_settings(config_file)
    except AmazonListsConfigError as exc:
        return {"status": NIGHT_CONFIG_UNREADABLE, "reason_code": exc.reason_code}
    except Exception:
        return {"status": NIGHT_CONFIG_UNREADABLE, "reason_code": "unexpected_error"}
    tonight = [listing for listing in settings.lists if listing.weekday == run_date.weekday()]
    if not tonight:
        return None
    try:
        history = AmazonListHistory.read_only(history_file)
        with history.reading():
            night = history.pass_on(run_date)
            refused = REFUSED in history.failure_codes_on(run_date)
            stored_tonight = {
                (listing.marketplace, listing.list_id)
                for listing in tonight
                if history.snapshot(listing.marketplace, listing.list_id, run_date) is not None
            }
    except HistoryError as exc:
        if exc.reason_code == MISSING:
            return {"status": NIGHT_HISTORY_MISSING}
        return {"status": NIGHT_HISTORY_UNREADABLE, "reason_code": exc.reason_code}
    except Exception:
        return {"status": NIGHT_HISTORY_UNREADABLE, "reason_code": "unexpected_error"}
    if night is None:
        return {"status": NIGHT_NOT_RUN, "catch_up": [listing.list_id for listing in tonight]}
    if night.record.ended_at_utc is None:
        return {"status": NIGHT_STARTED, "refused": refused}
    names = _names(settings)
    stored = [outcome for outcome in night.outcomes if outcome.outcome == STORED]
    failed = [
        {
            "name": names.get((outcome.marketplace, outcome.list_id), outcome.list_id),
            "list_id": outcome.list_id,
            "reason_code": str(outcome.reason_code or ""),
        }
        for outcome in night.outcomes
        if outcome.outcome != STORED
    ]
    recorded = {(outcome.marketplace, outcome.list_id) for outcome in night.outcomes}
    not_stored = {(outcome.marketplace, outcome.list_id) for outcome in night.outcomes if outcome.outcome != STORED}
    for listing in tonight:
        key = (listing.marketplace, listing.list_id)
        if key not in recorded and key not in stored_tonight:
            failed.append({"name": listing.display_name, "list_id": listing.list_id, "reason_code": LIST_NOT_READ})
            not_stored.add(key)
    if not stored and not failed:
        status = NIGHT_UNKNOWN
    elif not failed:
        status = NIGHT_STORED
    else:
        status = NIGHT_PARTIAL if stored else NIGHT_FAILED
    # Only the night's lists: the newest pass may be a manual one that failed an overdue list of another weekday.
    catch_up = [listing.list_id for listing in tonight if (listing.marketplace, listing.list_id) in not_stored]
    return {"status": status, "stored": len(stored), "failed": failed, "refused": refused, "catch_up": catch_up}


def refused_tonight(night: Mapping[str, Any]) -> bool:
    """Whether Amazon refused a list in any pass of the night's date: no manual pass may follow that day (ADR 0026)."""
    return bool(night.get("refused")) or any(
        item.get("reason_code") == REFUSED for item in _entries(night.get("failed"))
    )


def catch_up_command(night: Mapping[str, Any]) -> str:
    """The manual pass that reads the night's lists not stored, each named with ``--list``.

    Without ``--list`` the pass reads the oldest missing lists, which may not
    be the night's. Each identifier is quoted for the shell, a plain token
    left as it is. With no list of the night to catch up (the night's pass
    failed only lists of other weekdays) the bare command remains: it reads
    the oldest missing lists, those among them.
    """
    ids = night.get("catch_up")
    named = [item for item in (ids if isinstance(ids, list) else []) if isinstance(item, str)]
    return " ".join([MANUAL_PASS, *(f"--list {shlex.quote(item)}" for item in named)])


# --- The doctor -----------------------------------------------------------------------------


def doctor_fact(*, history_file: Path, config_file: Path) -> dict[str, Any]:
    """The doctor's Amazon list fact: the last pass and each configured list's last snapshot and failure.

    Read-only: the history is opened only if it exists, and nothing is created.
    ``status`` is ``ok``, ``missing`` (no history file at the path; why is
    not told) or ``unreadable`` with its reason code. The history file is named
    by its file name, never by its path. Never raises.
    """
    fact: dict[str, Any] = {"history_file": history_file.name}
    settings: PassSettings | None = None
    try:
        settings = load_settings(config_file)
    except AmazonListsConfigError as exc:
        fact["config_reason_code"] = exc.reason_code
    except Exception:
        fact["config_reason_code"] = "unexpected_error"
    try:
        history = AmazonListHistory.read_only(history_file)
        with history.reading():
            last = history.last_pass()
            lists = [_list_fact(history, listing) for listing in settings.lists] if settings is not None else []
    except HistoryError as exc:
        if exc.reason_code == MISSING:
            return {**fact, "status": "missing"}
        return {**fact, "status": "unreadable", "reason_code": exc.reason_code}
    except Exception:
        return {**fact, "status": "unreadable", "reason_code": "unexpected_error"}
    fact["status"] = "ok"
    fact["last_pass"] = (
        None
        if last is None
        else {
            "date": last.pass_date.isoformat(),
            "finished": last.ended_at_utc is not None,
            "scheduled": last.scheduled,
        }
    )
    fact["lists"] = lists
    return fact


def _list_fact(history: AmazonListHistory, listing: ListConfig) -> dict[str, Any]:
    status = history.list_status(listing.marketplace, listing.list_id)
    failure = history.last_failure(listing.marketplace, listing.list_id)
    return {
        "marketplace": listing.marketplace,
        "list_id": listing.list_id,
        "display_name": listing.display_name,
        "last_good_snapshot": status.last_good_snapshot.isoformat() if status.last_good_snapshot else None,
        "last_failure_date": failure[0].isoformat() if failure else None,
        "last_failure_reason_code": failure[1] if failure else None,
    }


def doctor_lines(fact: Mapping[str, Any]) -> list[str]:
    """The doctor's Russian lines for the Amazon lists: one on the last pass, then one a configured list."""
    name = str(fact.get("history_file") or HISTORY_FILENAME)
    status = fact.get("status")
    if status == "missing":
        return [f"Списки Amazon: файла истории {name} на этой машине нет."]
    if status != "ok":
        return [f"Списки Amazon: файл истории {name} не читается ({fact.get('reason_code') or 'причина неизвестна'})."]
    last = fact.get("last_pass")
    if isinstance(last, Mapping):
        finished = "завершён" if last.get("finished") else "не завершён (идёт сейчас или был прерван)"
        lines = [f"Списки Amazon: последний сбор {last.get('date')}, {finished}."]
    else:
        lines = ["Списки Amazon: сбор ещё не проводился."]
    if fact.get("config_reason_code"):
        lines.append(f"Списки Amazon: файл настройки списков не читается ({fact['config_reason_code']}).")
    lists = _entries(fact.get("lists"))
    several = len({item.get("marketplace") for item in lists}) > 1
    for item in lists:
        label = str(item.get("display_name") or item.get("list_id"))
        if several:
            label += f" ({item.get('marketplace')})"
        snapshot = item.get("last_good_snapshot")
        line = f"— {label}: " + (f"последний снимок {snapshot}" if snapshot else "снимков нет")
        if item.get("last_failure_reason_code"):
            line += f"; последний сбой {item.get('last_failure_date')} ({item['last_failure_reason_code']})"
        lines.append(line + ".")
    return lines

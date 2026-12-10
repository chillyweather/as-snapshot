"""The Amazon list history: dated snapshots of the Best Sellers lists, in one SQLite file (#1319, ADR 0026).

This is the only module that opens the file. The file lives on the machine,
outside the checkout (``AUTOSCOUT_AMAZON_LISTS_DIR``, by default
``~/.local/share/autoscout/amazon-lists/``). It is not part of the State Store
and is never exported to Git; losing it loses the history and nothing else.

Snapshots are append-only. A list has at most one snapshot a date, written in
one transaction with all of its positions; an earlier snapshot is never
updated or deleted. Every snapshot and position carries its marketplace, so
the same category number on two marketplaces is two lists.

The file also keeps the pass record (#1320), append-only too: each pass's date
and start, written as the pass starts; one outcome for each list the pass
selected, stored or failed with a reason code; and the pass's end. A file of
schema version 1 is given the pass record's tables in place, its snapshots
kept.

What the history knows about one book is read with
:meth:`AmazonListHistory.book` (#1321): one answer a marketplace, derived from
the snapshots when asked and never stored a second time. Nothing prunes the
history, so every snapshot stays answerable for as long as the file exists.
"""

from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import Any

from autoscout.isbn_completion import isbn13
from autoscout.repository_root import repository_root

HISTORY_DIR_ENV = "AUTOSCOUT_AMAZON_LISTS_DIR"
DEFAULT_HISTORY_DIR = Path("~/.local/share/autoscout/amazon-lists")
HISTORY_FILENAME = "history.sqlite3"
SCHEMA_VERSION = 2

LOCATION_REFUSED = "amazon_history_location_refused"
UNUSABLE = "amazon_history_unusable"
SNAPSHOT_EXISTS = "amazon_snapshot_exists"
SCHEMA_UNKNOWN = "amazon_history_schema"
MISSING = "amazon_history_missing"

STORED = "stored"
FAILED = "failed"

# How long a writer waits for another connection's lock: SQLite's own default in Python.
_WRITER_BUSY_SECONDS = 5.0


class HistoryError(Exception):
    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True)
class StoredPosition:
    """One position of a snapshot. Title, author, rating and count are ``None`` where the page sent no card.

    ``has_card`` says which: a position without a card carries only its
    identifier and rank, and its missing rating is not a book without ratings.
    """

    rank: int
    identifier: str
    kind: str
    isbn13: str | None
    has_card: bool
    title: str | None
    author: str | None
    rating: str | None
    ratings_count: int | None


@dataclass(frozen=True)
class Snapshot:
    marketplace: str
    list_id: str
    snapshot_date: date
    category_number: int
    display_name: str
    captured_at_utc: str
    positions: tuple[StoredPosition, ...]


@dataclass(frozen=True)
class PassRecord:
    """One pass: its date (the snapshot date), its start and end in UTC, and whether the timer started it.

    ``ended_at_utc`` is ``None`` while the pass runs, and for a pass that
    died before it could record its end.
    """

    pass_date: date
    scheduled: bool
    started_at_utc: str
    ended_at_utc: str | None


@dataclass(frozen=True)
class ListOutcome:
    """One list's recorded outcome in one pass: ``stored``, or ``failed`` with its reason code."""

    marketplace: str
    list_id: str
    outcome: str
    reason_code: str | None


@dataclass(frozen=True)
class PassReport:
    """One pass and the outcomes it recorded so far, in the order it recorded them (#1324)."""

    record: PassRecord
    outcomes: tuple[ListOutcome, ...]


@dataclass(frozen=True)
class ListStatus:
    """What the pass record and the snapshots say about one list.

    ``last_outcome`` is ``stored`` or ``failed`` in the newest pass that
    selected the list, with that pass's date and, for a failure, its reason
    code; all three are ``None`` when no recorded pass selected it.
    ``last_good_snapshot`` is the date of the list's newest snapshot.
    """

    last_outcome: str | None
    last_reason_code: str | None
    last_outcome_date: date | None
    last_good_snapshot: date | None


@dataclass(frozen=True)
class BookPosition:
    """The book's place in one list whose newest snapshot holds it.

    ``snapshot_date``, ``category_number`` and ``display_name`` are that newest snapshot's.
    ``previous_snapshot_date`` is the date of the list's stored snapshot just
    before it, whichever date that is: a week without a snapshot is skipped,
    never filled. ``previous_rank`` is the book's rank in that snapshot,
    ``None`` when the book was not on it or the list has no earlier snapshot.
    ``first_seen`` is the date of the list's earliest snapshot holding the
    book and ``weeks_on_list`` the number of the list's snapshots holding it.
    """

    list_id: str
    category_number: int
    display_name: str
    identifier: str
    snapshot_date: date
    rank: int
    previous_snapshot_date: date | None
    previous_rank: int | None
    first_seen: date
    weeks_on_list: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "list_id": self.list_id,
            "category_number": self.category_number,
            "display_name": self.display_name,
            "identifier": self.identifier,
            "snapshot_date": self.snapshot_date.isoformat(),
            "rank": self.rank,
            "previous_snapshot_date": _iso(self.previous_snapshot_date),
            "previous_rank": self.previous_rank,
            "first_seen": self.first_seen.isoformat(),
            "weeks_on_list": self.weeks_on_list,
        }


@dataclass(frozen=True)
class MarketplaceAnswer:
    """What the lists of one marketplace say about one book; no value comes from another marketplace.

    ``positions`` holds one position for each list whose newest snapshot holds
    the book, in ``list_id`` order; it is empty for a book that dropped off
    every list, which still has its ``last_seen``: the newest snapshot date of
    any list of the marketplace holding it.

    ``rating``, ``ratings_count`` and ``rating_date`` come from the newest
    snapshot of the marketplace in which a card of the book was read, so a
    card-less position keeps the rating of an earlier card with that card's
    date. When one date has several such cards, the one of the snapshot
    captured last is taken, then the one of the first list by ``list_id``,
    then the best rank. A card that showed no rating
    gives ``None`` rating and count with its date; with no card ever read all
    three are ``None``.
    """

    marketplace: str
    positions: tuple[BookPosition, ...]
    rating: str | None
    ratings_count: int | None
    rating_date: date | None
    last_seen: date

    def as_dict(self) -> dict[str, Any]:
        """The answer with its dates as ISO strings, for ``json.dumps``."""
        return {
            "marketplace": self.marketplace,
            "positions": [position.as_dict() for position in self.positions],
            "rating": self.rating,
            "ratings_count": self.ratings_count,
            "rating_date": _iso(self.rating_date),
            "last_seen": self.last_seen.isoformat(),
        }


def history_dir() -> Path:
    """``AUTOSCOUT_AMAZON_LISTS_DIR``, else ``~/.local/share/autoscout/amazon-lists``; a relative path is the checkout's."""
    configured = os.environ.get(HISTORY_DIR_ENV, "").strip()
    directory = Path(configured or DEFAULT_HISTORY_DIR).expanduser()
    return directory if directory.is_absolute() else repository_root() / directory


def location_refused(path: Path) -> bool:
    """Whether *path* could put the history in Git or on the review page.

    The weekly run commits what Git does not ignore, and the review page is
    served by the same user, so the checkout and the served directory are
    refused, everything under them too. Both the path as configured
    (absolute and normalised, not resolved) and its resolved destination are
    checked, against both forms of each refused directory: a symbolic link
    cannot hide the history inside either, nor lead from inside either to
    somewhere else.
    """
    from autoscout.review_page import REVIEW_PAGE_DIR

    def forms(location: Path) -> set[Path]:
        return {Path(os.path.abspath(location)), location.resolve()}

    tops = forms(repository_root()) | forms(Path(REVIEW_PAGE_DIR).expanduser())
    return any(place == top or top in place.parents for place in forms(path) for top in tops)


def check_location(path: Path) -> Path:
    """*path*, once it is known to be a usable place for the history file; its directory is created.

    Nothing is opened as SQLite here, so a pass can check the place and take
    its lock before it opens the file. A place the history may not live
    raises :class:`HistoryError` with ``amazon_history_location_refused``, and
    one that cannot be resolved or created with ``amazon_history_unusable``.
    """
    # The file itself is checked too: a symbolic link named like the history may point anywhere.
    try:
        refused = location_refused(path.parent) or ((path.is_symlink() or path.exists()) and location_refused(path))
    except (RuntimeError, OSError) as exc:
        # A path that cannot be resolved, such as a symbolic link loop (``RuntimeError`` before Python 3.13).
        raise _unusable(exc) from exc
    if refused:
        raise HistoryError(LOCATION_REFUSED, "the Amazon list history may not live in the checkout or the review page")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _unusable(exc) from exc
    return path


_SNAPSHOT_SCHEMA = """
CREATE TABLE snapshots (
    marketplace TEXT NOT NULL,
    list_id TEXT NOT NULL,
    snapshot_date TEXT NOT NULL,
    category_number INTEGER NOT NULL,
    display_name TEXT NOT NULL,
    captured_at_utc TEXT NOT NULL,
    PRIMARY KEY (marketplace, list_id, snapshot_date)
);
CREATE TABLE positions (
    marketplace TEXT NOT NULL,
    list_id TEXT NOT NULL,
    snapshot_date TEXT NOT NULL,
    rank INTEGER NOT NULL CHECK (rank > 0),
    identifier TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('print', 'other')),
    isbn13 TEXT,
    has_card INTEGER NOT NULL CHECK (has_card IN (0, 1)),
    title TEXT,
    author TEXT,
    rating TEXT,
    ratings_count INTEGER,
    PRIMARY KEY (marketplace, list_id, snapshot_date, rank),
    FOREIGN KEY (marketplace, list_id, snapshot_date) REFERENCES snapshots (marketplace, list_id, snapshot_date)
);
CREATE INDEX positions_by_identifier ON positions (identifier);
CREATE INDEX positions_by_isbn13 ON positions (isbn13);
CREATE TRIGGER snapshots_append_only_update BEFORE UPDATE ON snapshots
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
CREATE TRIGGER snapshots_append_only_delete BEFORE DELETE ON snapshots
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
CREATE TRIGGER positions_append_only_update BEFORE UPDATE ON positions
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
CREATE TRIGGER positions_append_only_delete BEFORE DELETE ON positions
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
"""

# Schema version 2 (#1320): the pass record.
_PASS_SCHEMA = """
CREATE TABLE passes (
    pass_id INTEGER PRIMARY KEY,
    pass_date TEXT NOT NULL,
    started_at_utc TEXT NOT NULL,
    scheduled INTEGER NOT NULL CHECK (scheduled IN (0, 1))
);
CREATE TABLE pass_lists (
    pass_id INTEGER NOT NULL REFERENCES passes (pass_id),
    marketplace TEXT NOT NULL,
    list_id TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('stored', 'failed')),
    reason_code TEXT,
    CHECK ((outcome = 'stored') = (reason_code IS NULL)),
    PRIMARY KEY (pass_id, marketplace, list_id)
);
CREATE TABLE pass_ends (
    pass_id INTEGER PRIMARY KEY REFERENCES passes (pass_id),
    ended_at_utc TEXT NOT NULL
);
CREATE INDEX passes_by_date ON passes (pass_date);
CREATE INDEX pass_lists_by_list ON pass_lists (marketplace, list_id);
CREATE TRIGGER passes_append_only_update BEFORE UPDATE ON passes
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
CREATE TRIGGER passes_append_only_delete BEFORE DELETE ON passes
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
CREATE TRIGGER pass_lists_append_only_update BEFORE UPDATE ON pass_lists
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
CREATE TRIGGER pass_lists_append_only_delete BEFORE DELETE ON pass_lists
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
CREATE TRIGGER pass_ends_append_only_update BEFORE UPDATE ON pass_ends
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
CREATE TRIGGER pass_ends_append_only_delete BEFORE DELETE ON pass_ends
BEGIN SELECT RAISE(ABORT, 'the Amazon list history is append-only'); END;
"""


class AmazonListHistory:
    """The history file at *path*, created with its schema when it does not exist.

    A file or directory that cannot be opened, created, read or written raises
    :class:`HistoryError` with ``amazon_history_unusable``, from here and from
    every method. :meth:`read_only` opens an existing file without creating or
    changing anything, and :meth:`reading` makes several reads describe one
    state of the file.
    """

    _read_only = False
    # The connection whose read transaction :meth:`reading` holds; every read method reuses it.
    _pinned: sqlite3.Connection | None = None

    def __init__(self, path: Path) -> None:
        self.path = check_location(path)
        with self._connection() as connection:
            # A current file needs no write lock, so a reader never waits on a pass writing it.
            if connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
                return
            connection.execute("BEGIN IMMEDIATE")
            try:
                # Read again under the write lock, so two passes opening a new or version-1 file migrate it once.
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    _execute_script(connection, _SNAPSHOT_SCHEMA + _PASS_SCHEMA)
                elif version == 1:
                    _execute_script(connection, _PASS_SCHEMA)
                elif version != SCHEMA_VERSION:
                    raise HistoryError(SCHEMA_UNKNOWN, f"the history file has schema {version}, not {SCHEMA_VERSION}")
                if version != SCHEMA_VERSION:
                    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")

    @classmethod
    def read_only(cls, path: Path) -> AmazonListHistory:
        """The existing history file at *path*, opened for reading only (#1322).

        Nothing is created, migrated or written: no directory, no file, no
        schema. Only a path that does not exist raises :class:`HistoryError`
        with ``amazon_history_missing``; a directory or another file that is
        not a regular file there, a symbolic link to nothing, or a path that
        cannot be examined (its directory refuses access) is
        ``amazon_history_unusable``. A place the history may not live is
        ``amazon_history_location_refused``, and a file of another schema
        version ``amazon_history_schema``.

        A reader never waits: a file another process holds locked fails at
        once as ``amazon_history_unusable``, here and from every read. Every
        write method of the returned history fails as ``amazon_history_unusable``.
        """
        try:
            os.lstat(path)
        except FileNotFoundError:
            raise HistoryError(MISSING, "the Amazon list history file does not exist") from None
        except OSError as exc:
            raise _unusable(exc) from exc
        try:
            refused = location_refused(path.parent) or location_refused(path)
            # Followed through a symbolic link: the file the link names must be a regular file.
            regular = stat.S_ISREG(os.stat(path).st_mode)
        except (RuntimeError, OSError) as exc:
            # A path that cannot be resolved, such as a symbolic link loop or one to nothing.
            raise _unusable(exc) from exc
        if refused:
            raise HistoryError(
                LOCATION_REFUSED, "the Amazon list history may not live in the checkout or the review page"
            )
        if not regular:
            raise HistoryError(UNUSABLE, "the Amazon list history is not a regular file")
        history = cls.__new__(cls)
        history.path = path
        history._read_only = True
        with history._connection() as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise HistoryError(SCHEMA_UNKNOWN, f"the history file has schema {version}, not {SCHEMA_VERSION}")
        return history

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            # A read-only history opens the file as it is: SQLite's read-only mode creates and changes nothing.
            # It never waits on a lock either (#1322): the weekly stage skips a busy history rather than wait.
            target, uri = (self.path.resolve().as_uri() + "?mode=ro", True) if self._read_only else (self.path, False)
            timeout = 0.0 if self._read_only else _WRITER_BUSY_SECONDS
            with closing(sqlite3.connect(target, isolation_level=None, uri=uri, timeout=timeout)) as connection:
                connection.execute("PRAGMA foreign_keys = ON")
                yield connection
        except (sqlite3.Error, OSError) as exc:
            raise _unusable(exc) from exc

    @contextmanager
    def _reader(self) -> Iterator[sqlite3.Connection]:
        """A connection for reads, in one read transaction: the one :meth:`reading` holds, else its own."""
        if self._pinned is not None:
            try:
                yield self._pinned
            except sqlite3.Error as exc:
                raise _unusable(exc) from exc
            return
        with self._connection() as connection:
            connection.execute("BEGIN")
            try:
                yield connection
            finally:
                connection.execute("COMMIT")

    @contextmanager
    def reading(self) -> Iterator[None]:
        """Pin one read transaction: every read made inside describes the same state of the history (#1322).

        The read lock is taken on entry, so a pass that writes meanwhile
        lands before every read or after every read, never between two.
        Only reads may be made inside. A ``reading`` inside another reuses
        its transaction.
        """
        if self._pinned is not None:
            yield
            return
        with self._connection() as connection:
            connection.execute("BEGIN")
            try:
                # Any read takes the read lock, and with it the state every later read sees.
                connection.execute("SELECT COUNT(*) FROM snapshots").fetchone()
                self._pinned = connection
                yield
            finally:
                self._pinned = None
                connection.execute("COMMIT")

    def append_snapshot(self, snapshot: Snapshot, *, pass_id: int | None = None) -> None:
        """Store *snapshot* with all its positions in one transaction; a second one for its list and date is refused.

        With *pass_id*, the list's ``stored`` outcome in that pass is written in the same transaction.
        """
        key = (snapshot.marketplace, snapshot.list_id, snapshot.snapshot_date.isoformat())
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if connection.execute(
                    "SELECT 1 FROM snapshots WHERE marketplace = ? AND list_id = ? AND snapshot_date = ?", key
                ).fetchone():
                    raise HistoryError(SNAPSHOT_EXISTS, "the list already has a snapshot on this date")
                connection.execute(
                    "INSERT INTO snapshots VALUES (?, ?, ?, ?, ?, ?)",
                    (*key, snapshot.category_number, snapshot.display_name, snapshot.captured_at_utc),
                )
                connection.executemany(
                    "INSERT INTO positions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            *key,
                            position.rank,
                            position.identifier,
                            position.kind,
                            position.isbn13,
                            int(position.has_card),
                            position.title,
                            position.author,
                            position.rating,
                            position.ratings_count,
                        )
                        for position in snapshot.positions
                    ],
                )
                if pass_id is not None:
                    connection.execute(
                        "INSERT INTO pass_lists VALUES (?, ?, ?, ?, NULL)",
                        (pass_id, snapshot.marketplace, snapshot.list_id, STORED),
                    )
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")

    def snapshot(self, marketplace: str, list_id: str, snapshot_date: date) -> Snapshot | None:
        """The snapshot of one list on one date, positions in rank order; ``None`` when that date has none.

        A date without a snapshot is missing, never answered with another date's snapshot.
        """
        key = (marketplace, list_id, snapshot_date.isoformat())
        with self._reader() as connection:
            row = connection.execute(
                "SELECT category_number, display_name, captured_at_utc FROM snapshots"
                " WHERE marketplace = ? AND list_id = ? AND snapshot_date = ?",
                key,
            ).fetchone()
            if row is None:
                return None
            positions = connection.execute(
                "SELECT rank, identifier, kind, isbn13, has_card, title, author, rating, ratings_count FROM positions"
                " WHERE marketplace = ? AND list_id = ? AND snapshot_date = ? ORDER BY rank",
                key,
            ).fetchall()
        return Snapshot(
            marketplace=marketplace,
            list_id=list_id,
            snapshot_date=snapshot_date,
            category_number=row[0],
            display_name=row[1],
            captured_at_utc=row[2],
            positions=tuple(
                StoredPosition(
                    rank=rank,
                    identifier=identifier,
                    kind=kind,
                    isbn13=isbn13,
                    has_card=bool(has_card),
                    title=title,
                    author=author,
                    rating=rating,
                    ratings_count=ratings_count,
                )
                for rank, identifier, kind, isbn13, has_card, title, author, rating, ratings_count in positions
            ),
        )

    def newest_snapshot_date(self, marketplace: str, list_id: str) -> date | None:
        with self._reader() as connection:
            row = connection.execute(
                "SELECT MAX(snapshot_date) FROM snapshots WHERE marketplace = ? AND list_id = ?",
                (marketplace, list_id),
            ).fetchone()
        return date.fromisoformat(row[0]) if row[0] else None

    def newest_snapshot_dates(self) -> dict[str, dict[str, date]]:
        """The date of every stored list's newest snapshot: marketplace, then list, each by name (#1322)."""
        with self._reader() as connection:
            rows = connection.execute(
                "SELECT marketplace, list_id, MAX(snapshot_date) FROM snapshots GROUP BY marketplace, list_id"
                " ORDER BY marketplace, list_id"
            ).fetchall()
        newest: dict[str, dict[str, date]] = {}
        for marketplace, list_id, snapshot_date in rows:
            newest.setdefault(marketplace, {})[list_id] = date.fromisoformat(snapshot_date)
        return newest

    def has_snapshot_since(self, marketplace: str, list_id: str, since: date) -> bool:
        """Whether the list has a snapshot dated on or after *since*."""
        newest = self.newest_snapshot_date(marketplace, list_id)
        return newest is not None and newest >= since

    # --- One book ----------------------------------------------------------------------------

    def book(self, isbn: str) -> tuple[MarketplaceAnswer, ...]:
        """What the stored lists say about the print book *isbn*, one answer a marketplace, by marketplace name.

        *isbn* is an ISBN-13 or ISBN-10, with or without hyphens and spaces.
        Only print positions are matched, through the ISBN-13 derived from
        their identifier, so a Kindle or audio identifier is never returned.
        An invalid ISBN, or one on no stored list, answers with no answer.

        Every print identifier that derives *isbn* is the same book: in a list
        whose snapshot holds it under two identifiers, the better rank (and
        its identifier) is the book's rank there, and the snapshot counts
        once toward ``weeks_on_list``.

        All reads are one read transaction, so the answer describes one state
        of the history even while a pass writes it; no write lock is taken.
        """
        wanted = isbn13(isbn)
        if not wanted:
            return ()
        with self._reader() as connection:
            rows = connection.execute(
                "SELECT marketplace, list_id, snapshot_date, rank, identifier, has_card, rating, ratings_count,"
                " captured_at_utc FROM positions JOIN snapshots USING (marketplace, list_id, snapshot_date)"
                " WHERE isbn13 = ? AND kind = 'print'",
                (wanted,),
            ).fetchall()
            snapshots = connection.execute(
                "SELECT marketplace, list_id, snapshot_date, display_name, category_number FROM snapshots"
                " WHERE (marketplace, list_id) IN"
                " (SELECT marketplace, list_id FROM positions WHERE isbn13 = ? AND kind = 'print')"
                " ORDER BY snapshot_date DESC",
                (wanted,),
            ).fetchall()
        return tuple(
            _marketplace_answer(marketplace, rows, snapshots) for marketplace in sorted({row[0] for row in rows})
        )

    def newest_position_kinds(self) -> dict[str, dict[str, int]]:
        """For each marketplace, the positions of its lists' newest snapshots by identifier kind (#1322).

        Every list the history holds counts with its newest snapshot, whatever
        its date: the positions a lookup by ISBN can answer from (``print``)
        and the Kindle and audio ones it never matches (``other``). Both kinds
        are always present, ``0`` when none is stored.
        """
        with self._reader() as connection:
            rows = connection.execute(
                "SELECT marketplace, kind, COUNT(*) FROM positions JOIN ("
                "SELECT marketplace, list_id, MAX(snapshot_date) AS snapshot_date FROM snapshots"
                " GROUP BY marketplace, list_id"
                ") AS newest USING (marketplace, list_id, snapshot_date) GROUP BY marketplace, kind"
            ).fetchall()
        kinds: dict[str, dict[str, int]] = {}
        for marketplace, kind, count in rows:
            kinds.setdefault(marketplace, {"print": 0, "other": 0})[kind] = count
        return dict(sorted(kinds.items()))

    # --- The pass record ---------------------------------------------------------------------

    def start_pass(self, pass_date: date, started_at_utc: str, *, scheduled: bool) -> int:
        """Record that a pass starts on *pass_date*; returns the pass's identifier."""
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT INTO passes (pass_date, started_at_utc, scheduled) VALUES (?, ?, ?)",
                (pass_date.isoformat(), started_at_utc, int(scheduled)),
            )
            pass_id = cursor.lastrowid
        assert pass_id is not None
        return pass_id

    def record_failure(self, pass_id: int, marketplace: str, list_id: str, reason_code: str) -> None:
        """Record that the list failed in the pass with *reason_code*. A stored list is recorded with its snapshot."""
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO pass_lists VALUES (?, ?, ?, ?, ?)", (pass_id, marketplace, list_id, FAILED, reason_code)
            )

    def end_pass(self, pass_id: int, ended_at_utc: str) -> None:
        with self._connection() as connection:
            connection.execute("INSERT INTO pass_ends VALUES (?, ?)", (pass_id, ended_at_utc))

    def pass_started_on(self, pass_date: date) -> bool:
        """Whether a pass started on *pass_date*, whether it finished, failed or still runs."""
        with self._reader() as connection:
            row = connection.execute("SELECT 1 FROM passes WHERE pass_date = ? LIMIT 1", (pass_date.isoformat(),))
            return row.fetchone() is not None

    def last_pass(self) -> PassRecord | None:
        """The pass that started last; ``None`` when no pass was recorded."""
        with self._reader() as connection:
            row = connection.execute(
                "SELECT pass_date, scheduled, started_at_utc, ended_at_utc FROM passes"
                " LEFT JOIN pass_ends USING (pass_id) ORDER BY pass_id DESC LIMIT 1"
            ).fetchone()
        if row is None:
            return None
        return PassRecord(date.fromisoformat(row[0]), bool(row[1]), row[2], row[3])

    def pass_on(self, pass_date: date) -> PassReport | None:
        """The pass that started last on *pass_date*, with the outcomes it recorded; ``None`` when none started.

        Both are read in one read transaction. A pass still running has no
        outcome yet for the lists it has not finished.
        """
        with self.reading(), self._reader() as connection:
            row = connection.execute(
                "SELECT pass_id, pass_date, scheduled, started_at_utc, ended_at_utc FROM passes"
                " LEFT JOIN pass_ends USING (pass_id) WHERE pass_date = ? ORDER BY pass_id DESC LIMIT 1",
                (pass_date.isoformat(),),
            ).fetchone()
            if row is None:
                return None
            outcomes = connection.execute(
                "SELECT marketplace, list_id, outcome, reason_code FROM pass_lists WHERE pass_id = ? ORDER BY rowid",
                (row[0],),
            ).fetchall()
        record = PassRecord(date.fromisoformat(row[1]), bool(row[2]), row[3], row[4])
        return PassReport(record, tuple(ListOutcome(*outcome) for outcome in outcomes))

    def failure_codes_on(self, pass_date: date) -> frozenset[str]:
        """The reason codes of the lists any pass that started on *pass_date* failed (#1324)."""
        with self._reader() as connection:
            rows = connection.execute(
                "SELECT DISTINCT reason_code FROM pass_lists JOIN passes USING (pass_id)"
                " WHERE pass_date = ? AND outcome = ?",
                (pass_date.isoformat(), FAILED),
            ).fetchall()
        return frozenset(str(row[0]) for row in rows if row[0])

    def last_failure(self, marketplace: str, list_id: str) -> tuple[date, str] | None:
        """The date and reason code of the newest pass that failed the list; ``None`` when none did (#1324)."""
        with self._reader() as connection:
            row = connection.execute(
                "SELECT pass_date, reason_code FROM pass_lists JOIN passes USING (pass_id)"
                " WHERE marketplace = ? AND list_id = ? AND outcome = ? ORDER BY pass_id DESC LIMIT 1",
                (marketplace, list_id, FAILED),
            ).fetchone()
        return None if row is None else (date.fromisoformat(row[0]), row[1])

    def list_status(self, marketplace: str, list_id: str) -> ListStatus:
        """The list's outcome in the newest pass that selected it, and the date of its newest snapshot.

        Both are read in one statement, so they describe one state of the
        history even while a pass writes it.
        """
        with self._reader() as connection:
            outcome, reason_code, outcome_date, newest = connection.execute(
                "SELECT last.outcome, last.reason_code, last.pass_date,"
                " (SELECT MAX(snapshot_date) FROM snapshots WHERE marketplace = :marketplace AND list_id = :list_id)"
                " FROM (SELECT 1) LEFT JOIN ("
                "SELECT outcome, reason_code, pass_date FROM pass_lists JOIN passes USING (pass_id)"
                " WHERE marketplace = :marketplace AND list_id = :list_id ORDER BY pass_id DESC LIMIT 1"
                ") AS last",
                {"marketplace": marketplace, "list_id": list_id},
            ).fetchone()
        return ListStatus(
            outcome,
            reason_code,
            date.fromisoformat(outcome_date) if outcome_date else None,
            date.fromisoformat(newest) if newest else None,
        )


def _marketplace_answer(marketplace: str, rows: list[Any], snapshots: list[Any]) -> MarketplaceAnswer:
    """The answer for *marketplace* from the book's position *rows* and its lists' *snapshots*, newest first."""
    # The book's best rank and its identifier in each snapshot holding it: (list_id, date) -> (rank, identifier).
    held: dict[tuple[str, str], tuple[int, str]] = {}
    for row_marketplace, list_id, snapshot_date, rank, identifier, *_ in rows:
        if row_marketplace == marketplace:
            key = (list_id, snapshot_date)
            held[key] = min(held.get(key, (rank, identifier)), (rank, identifier))
    # Each list's snapshot dates, newest first, and the display name and category number of its newest snapshot.
    dates: dict[str, list[str]] = {}
    names: dict[str, tuple[str, int]] = {}
    for snapshot_marketplace, list_id, snapshot_date, display_name, category_number in snapshots:
        if snapshot_marketplace == marketplace:
            names.setdefault(list_id, (display_name, category_number))
            dates.setdefault(list_id, []).append(snapshot_date)

    positions = []
    for list_id in sorted(dates):
        newest = dates[list_id][0]
        previous = dates[list_id][1] if len(dates[list_id]) > 1 else None
        if (list_id, newest) not in held:
            continue
        rank, identifier = held[(list_id, newest)]
        seen = sorted(snapshot_date for held_list, snapshot_date in held if held_list == list_id)
        on_previous = held.get((list_id, previous)) if previous else None
        positions.append(
            BookPosition(
                list_id=list_id,
                category_number=names[list_id][1],
                display_name=names[list_id][0],
                identifier=identifier,
                snapshot_date=date.fromisoformat(newest),
                rank=rank,
                previous_snapshot_date=date.fromisoformat(previous) if previous else None,
                previous_rank=on_previous[0] if on_previous else None,
                first_seen=date.fromisoformat(seen[0]),
                weeks_on_list=len(seen),
            )
        )

    # The newest card: latest date, then the snapshot captured last, then the first list by list_id, then the best rank.
    cards = sorted(
        (row for row in rows if row[0] == marketplace and row[5]),
        key=lambda row: (_negated(row[2]), -datetime.fromisoformat(row[8]).timestamp(), row[1], row[3]),
    )
    card = cards[0] if cards else None
    return MarketplaceAnswer(
        marketplace=marketplace,
        positions=tuple(positions),
        rating=card[6] if card else None,
        ratings_count=card[7] if card else None,
        rating_date=date.fromisoformat(card[2]) if card else None,
        last_seen=date.fromisoformat(max(snapshot_date for _, snapshot_date in held)),
    )


def _negated(iso_date: str) -> int:
    """A sort key that puts the newest ISO date first."""
    return -date.fromisoformat(iso_date).toordinal()


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _execute_script(connection: sqlite3.Connection, script: str) -> None:
    """Run *script* statement by statement inside the caller's transaction, which ``executescript`` would commit."""
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    assert not statement.strip(), "the schema ends in an incomplete statement"


def _unusable(exc: BaseException) -> HistoryError:
    # The exception's class only: an OSError's text carries the file's path.
    return HistoryError(UNUSABLE, f"the Amazon list history cannot be opened or written ({type(exc).__name__})")


def history_path() -> Path:
    """The history file of this machine, in :func:`history_dir`."""
    return history_dir() / HISTORY_FILENAME


def open_history() -> AmazonListHistory:
    """The history of this machine, at :func:`history_path`."""
    return AmazonListHistory(history_path())

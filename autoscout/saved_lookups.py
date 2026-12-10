"""What a stage was told inside it, saved with its Saved Result (#1368).

Two stages of a night take their result from outside the run process inside
the stage, and leave it in the State Store rather than in files:

- the Housedb catalogue stage looks the selected Candidates up in Ourhouse's
  catalogue inside a tunnel window, then writes the findings to Candidate
  History offline;
- the Amazon List Marks read the machine-local Amazon list history, a SQLite
  file the list pass's own timer builds, then write the marks offline.

Saving their files would not do: the findings and marks are in the State
Store, and the history file holds far more than one night reads. So the night
saves what each stage was told at the one place it asks: the catalogue's
lookups (:class:`RecordedLookups`) and every read of the history
(:class:`RecordedHistory`). A Night Replay runs the stage on its own code with
those answers in place of Housedb and of the file (:class:`TapedLookups`,
:class:`TapedHistory`): no tunnel is opened and the file is never opened.
A question the night did not ask is a Tape Miss.

The lookups hold Ourhouse's catalogue findings as Candidate History keeps them;
the history reads hold list positions. Both live only on the machine-local tape.
"""

from __future__ import annotations

import contextlib
import json
from collections import deque
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any
from typing import TypeVar

from autoscout import saved_results
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import BookPosition
from autoscout.amazon_list_history import HistoryError
from autoscout.amazon_list_history import ListStatus
from autoscout.amazon_list_history import MarketplaceAnswer
from autoscout.recorded_failure import failure_record_or_name

# -- The Housedb catalogue's lookups ----------------------------------------------------

Finished = list[tuple[dict[str, Any], dict[str, Any]]]


def _asked(selected: Sequence[Mapping[str, Any]]) -> list[str]:
    """The question of one window's lookups: the identity keys of the selected Candidates, in order."""
    return [str(record.get("identity_key", "") or "") for record in selected]


class RecordedLookups:
    """The catalogue stage's lookups, run as on any night and kept in :attr:`answer`.

    The answer holds the Candidates asked about, the outcome of the window
    (counts, codes and tunnel facts) and each finished value with its place in
    the selection; ``None`` until the stage looked anything up.
    """

    def __init__(self) -> None:
        self.answer: dict[str, Any] | None = None

    def __call__(
        self, selected: Sequence[dict[str, Any]], check: Callable[[], dict[str, Any]], finished: Finished
    ) -> dict[str, Any]:
        asked = _asked(selected)
        try:
            outcome = check()
        except Exception as exc:
            self.answer = {"asked": asked, "raised": failure_record_or_name(exc)}
            raise
        places = {id(record): place for place, record in enumerate(selected)}
        found = [[places[id(record)], value] for record, value in finished if id(record) in places]
        self.answer = {"asked": asked, "outcome": dict(outcome), "found": found}
        return outcome


class TapedLookups:
    """The catalogue stage's lookups in a replay: the night's answer for the same Candidates, or a Tape Miss."""

    def __init__(self, answer: Mapping[str, Any] | None) -> None:
        self._answer = answer

    def __call__(
        self, selected: Sequence[dict[str, Any]], check: Callable[[], dict[str, Any]], finished: Finished
    ) -> dict[str, Any]:
        answer = self._answer
        self._answer = None
        if answer is None or answer.get("asked") != _asked(selected):
            raise saved_results.unanswered(f"the Housedb catalogue lookups of {len(selected)} Candidates")
        if "raised" in answer:
            raise saved_results.raised_again(answer["raised"])
        for place, value in answer.get("found") or []:
            finished.append((selected[int(place)], dict(value)))
        return dict(answer.get("outcome") or {})


# -- The Amazon list history's reads -------------------------------------------------


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _day(value: Any) -> date | None:
    return date.fromisoformat(value) if isinstance(value, str) else None


def _status(value: ListStatus) -> dict[str, Any]:
    return {
        "last_outcome": value.last_outcome,
        "last_reason_code": value.last_reason_code,
        "last_outcome_date": _iso(value.last_outcome_date),
        "last_good_snapshot": _iso(value.last_good_snapshot),
    }


def _status_of(value: Mapping[str, Any]) -> ListStatus:
    return ListStatus(
        value.get("last_outcome"),
        value.get("last_reason_code"),
        _day(value.get("last_outcome_date")),
        _day(value.get("last_good_snapshot")),
    )


def _position_of(value: Mapping[str, Any]) -> BookPosition:
    return BookPosition(
        list_id=str(value["list_id"]),
        category_number=int(value["category_number"]),
        display_name=str(value["display_name"]),
        identifier=str(value["identifier"]),
        snapshot_date=date.fromisoformat(value["snapshot_date"]),
        rank=int(value["rank"]),
        previous_snapshot_date=_day(value.get("previous_snapshot_date")),
        previous_rank=value.get("previous_rank"),
        first_seen=date.fromisoformat(value["first_seen"]),
        weeks_on_list=int(value["weeks_on_list"]),
    )


def _book(answers: tuple[MarketplaceAnswer, ...]) -> list[dict[str, Any]]:
    return [answer.as_dict() for answer in answers]


def _book_of(value: Sequence[Mapping[str, Any]]) -> tuple[MarketplaceAnswer, ...]:
    return tuple(
        MarketplaceAnswer(
            marketplace=str(answer["marketplace"]),
            positions=tuple(_position_of(position) for position in answer["positions"]),
            rating=answer.get("rating"),
            ratings_count=answer.get("ratings_count"),
            rating_date=_day(answer.get("rating_date")),
            last_seen=date.fromisoformat(answer["last_seen"]),
        )
        for answer in value
    )


def _newest(value: Mapping[str, Mapping[str, date]]) -> dict[str, dict[str, str]]:
    return {marketplace: {name: day.isoformat() for name, day in lists.items()} for marketplace, lists in value.items()}


def _newest_of(value: Mapping[str, Mapping[str, str]]) -> dict[str, dict[str, date]]:
    return {
        marketplace: {name: date.fromisoformat(day) for name, day in lists.items()}
        for marketplace, lists in value.items()
    }


def _same(value: Any) -> Any:
    return value


# Each read the stage makes, with how its value is kept on the tape and read back.
_READS: dict[str, tuple[Callable[[Any], Any], Callable[[Any], Any]]] = {
    "open": (lambda value: None, _same),
    "reading": (lambda value: None, _same),
    "list_status": (_status, _status_of),
    "newest_snapshot_dates": (_newest, _newest_of),
    "book": (_book, _book_of),
    "newest_position_kinds": (_same, _same),
}


_Value = TypeVar("_Value")


class _Reads:
    """The reads kept so far, each with its question (the read and its arguments) and its outcome."""

    def __init__(self) -> None:
        self.kept: list[dict[str, Any]] = []

    def keep(self, read: str, args: Sequence[Any], run: Callable[[], _Value]) -> _Value:
        try:
            value = run()
        except HistoryError as exc:
            self.kept.append({"read": read, "args": list(args), "error": exc.reason_code})
            raise
        except Exception as exc:
            self.kept.append({"read": read, "args": list(args), "raised": failure_record_or_name(exc)})
            raise
        self.kept.append({"read": read, "args": list(args), "value": _READS[read][0](value)})
        return value


class _RecordingHistory:
    """A history opened read-only whose every read is kept."""

    def __init__(self, history: AmazonListHistory, reads: _Reads) -> None:
        self._history = history
        self._reads = reads

    @contextlib.contextmanager
    def reading(self) -> Iterator[None]:
        with contextlib.ExitStack() as stack:
            self._reads.keep("reading", (), lambda: stack.enter_context(self._history.reading()))
            yield

    def list_status(self, marketplace: str, list_id: str) -> ListStatus:
        return self._reads.keep(
            "list_status", (marketplace, list_id), lambda: self._history.list_status(marketplace, list_id)
        )

    def newest_snapshot_dates(self) -> dict[str, dict[str, date]]:
        return self._reads.keep("newest_snapshot_dates", (), self._history.newest_snapshot_dates)

    def book(self, isbn: str) -> tuple[MarketplaceAnswer, ...]:
        return self._reads.keep("book", (isbn,), lambda: self._history.book(isbn))

    def newest_position_kinds(self) -> dict[str, dict[str, int]]:
        return self._reads.keep("newest_position_kinds", (), self._history.newest_position_kinds)


class RecordedHistory:
    """The stage's way to open the history: as on any night, read-only, with every read kept in :attr:`answer`."""

    def __init__(self, open_history: Callable[[Path], AmazonListHistory] = AmazonListHistory.read_only) -> None:
        self._open = open_history
        self._reads = _Reads()

    def __call__(self, path: Path) -> _RecordingHistory:
        # The path is this machine's, not part of the question: a replay never opens a file.
        history = self._reads.keep("open", (), lambda: self._open(path))
        return _RecordingHistory(history, self._reads)

    @property
    def answer(self) -> dict[str, Any]:
        return {"reads": list(self._reads.kept)}


def _question(read: str, args: Sequence[Any]) -> str:
    return json.dumps([read, list(args)], ensure_ascii=False, separators=(",", ":"))


class TapedHistory:
    """The history in a replay: each read answered as on the night, in the order recorded; another read is a Tape Miss.

    It is both the stage's way to open the history and the history it opens;
    no file is opened.
    """

    def __init__(self, answer: Mapping[str, Any] | None) -> None:
        self._queues: dict[str, deque[Mapping[str, Any]]] = {}
        for item in (answer or {}).get("reads") or []:
            if isinstance(item, Mapping) and item.get("read") in _READS:
                self._queues.setdefault(_question(str(item["read"]), item.get("args") or []), deque()).append(item)

    def __call__(self, path: Path) -> TapedHistory:
        self._answer("open", ())
        return self

    @contextlib.contextmanager
    def reading(self) -> Iterator[None]:
        self._answer("reading", ())
        yield

    def list_status(self, marketplace: str, list_id: str) -> ListStatus:
        return self._answer("list_status", (marketplace, list_id))  # type: ignore[no-any-return]

    def newest_snapshot_dates(self) -> dict[str, dict[str, date]]:
        return self._answer("newest_snapshot_dates", ())  # type: ignore[no-any-return]

    def book(self, isbn: str) -> tuple[MarketplaceAnswer, ...]:
        return self._answer("book", (isbn,))  # type: ignore[no-any-return]

    def newest_position_kinds(self) -> dict[str, dict[str, int]]:
        return self._answer("newest_position_kinds", ())  # type: ignore[no-any-return]

    def _answer(self, read: str, args: Sequence[Any]) -> Any:
        queue = self._queues.get(_question(read, args))
        if not queue:
            raise saved_results.unanswered(f"a read of the Amazon list history the night did not make ({read})")
        item = queue.popleft()
        if "error" in item:
            raise HistoryError(str(item["error"]), "the Amazon list history could not be read on the night")
        if "raised" in item:
            raise saved_results.raised_again(item["raised"])
        return _READS[read][1](item.get("value"))


__all__ = [
    "RecordedHistory",
    "RecordedLookups",
    "TapedHistory",
    "TapedLookups",
]

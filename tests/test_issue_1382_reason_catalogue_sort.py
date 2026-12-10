"""The sort's three-way verdict, its retry pass and its parallel calls (issue #1382).

The whole command runs in process against a fake model that stands where
``model_client_for(pin)`` returns the real client. The fake is thread-safe and
answers by the notes a request carries, never by call order, because up to
four calls run at once. Every note here is invented; no test reads
data/decision-corpus/ or calls a real model.
"""

from __future__ import annotations

import concurrent.futures
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from autoscout import model_client
from autoscout import reason_catalogue
from autoscout.model_client import ModelCallResult
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelFailure
from autoscout.model_client import ModelUsage
from autoscout.model_client import claude_output_schema
from tests.test_issue_1351_reason_catalogue import CATALOGUE_REASONS
from tests.test_issue_1351_reason_catalogue import Setup
from tests.test_issue_1351_reason_catalogue import _record

NOTE = "Слишком американская история, да ещё и сборник рецептов."
SPAN_AMERICAN = "Слишком американская история"
SPAN_FORMAT = "сборник рецептов"
GOOD = {"id": "too-american", "span": SPAN_AMERICAN}
UNKNOWN_ID = {"id": "too-american-story", "span": SPAN_AMERICAN}
BAD_SPAN = {"id": "format", "span": "кулинарная книга"}

# The fake's answer for a note: an item, or MISSING to leave the note out.
MISSING: dict[str, Any] = {}


def _answer(verdict: str, *reasons: dict[str, str]) -> dict[str, Any]:
    return {"verdict": verdict, "reasons": list(reasons)}


def _wait_until(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 5
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.005)


class ParallelFakeModel:
    """Answers by note text: an item, or a list of items, one per attempt of that note, the last one repeating.

    A note in ``failing`` makes its whole call fail. ``delay`` gives each call
    a sleep chosen by its notes, so tests can change the order calls finish in.
    Every call records usage the way the real client does.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.answers: dict[str, Any] = {}
        self.failing: set[str] = set()
        self.interrupting: set[str] = set()
        self.delay: Callable[[list[str]], float] = lambda notes: 0.0
        self.requests: list[dict[str, Any]] = []
        self.finished: list[list[str]] = []
        self.attempts: dict[str, int] = {}
        self.in_flight = 0
        self.most_in_flight = 0
        self.abort_calls = 0
        # A note mapped to an event waits for that event before it answers.
        self.held: dict[str, threading.Event] = {}

    def abort(self) -> None:
        with self.lock:
            self.abort_calls += 1

    def run(self, request: Any, *, timeout: float, runner: Any = None) -> ModelCallResult:
        files = {name: (request.working_dir / name).read_text(encoding="utf-8") for name in request.input_files}
        schema = json.loads(request.output_schema_path.read_text(encoding="utf-8"))
        items = json.loads(files["notes.json"])["items"]
        notes = [item["note"] for item in items]
        with self.lock:
            self.requests.append({"purpose": request.purpose, "notes": notes, "schema": schema, "files": files})
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
            attempts = {note: self.attempts.get(note, 0) for note in notes}
            for note in notes:
                self.attempts[note] = attempts[note] + 1
        try:
            time.sleep(self.delay(notes))
            for note in notes:
                if note in self.held:
                    assert self.held[note].wait(5), "a held call was never released"
            if set(notes) & self.interrupting:
                # Interrupt only once every parallel call has started.
                _wait_until(lambda: self.most_in_flight >= reason_catalogue.PARALLEL_CALLS)
                raise KeyboardInterrupt
            model_client._record_usage(
                request,
                "opencode-go",
                "invented-model",
                ModelUsage(input=100 * len(notes), output=7, list_cost_usd=0.125),
            )
            if set(notes) & self.failing:
                return ModelCallResult(ModelCallStatus.EXIT_NONZERO, 503, failure=ModelFailure.SERVICE_ERROR)
            payload = []
            for item in items:
                answer = self.answers[item["note"]]
                if isinstance(answer, list):
                    answer = answer[min(attempts[item["note"]], len(answer) - 1)]
                if answer is not MISSING:
                    payload.append({"item": item["item"], **answer})
            return ModelCallResult(ModelCallStatus.ANSWERED, payload={"items": payload})
        finally:
            with self.lock:
                self.in_flight -= 1
                self.finished.append(notes)

    def sort_requests(self) -> list[dict[str, Any]]:
        return [request for request in self.requests if request["purpose"] == reason_catalogue.PURPOSE_SORT]


class Sorting:
    """One corpus of invented notes beside a fake that answers them."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> None:
        self.setup = Setup(tmp_path, monkeypatch)
        self.model = ParallelFakeModel()
        self.model.answers = dict(answers)
        self.setup.model = self.model  # type: ignore[assignment]
        self.write(list(answers))

    def write(self, notes: list[str]) -> None:
        self.notes = list(notes)
        self.setup.write_corpus([_record(index, "reject", note, "2026-09-01") for index, note in enumerate(notes, 1)])

    def sort(self, *extra: str) -> int:
        return self.setup.sort(*extra)

    def label(self, note: str) -> dict[str, Any]:
        return next(label for label in self.setup.labels().values() if label["note"] == note)

    def cache_lines(self) -> list[dict[str, Any]]:
        path = self.setup.corpus.parent / reason_catalogue.CACHE_DIR_NAME / reason_catalogue.CACHE_FILE
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line]

    def cached_digests(self) -> set[str]:
        return {line["note_digest"] for line in self.cache_lines()}


def _digest(note: str) -> str:
    return reason_catalogue.note_digest("reject", note)


@pytest.fixture
def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Sorting]:
    def build(answers: dict[str, Any], name: str = "one") -> Sorting:
        return Sorting(tmp_path / name, monkeypatch, answers)

    return build


@pytest.mark.parametrize(
    ("answer", "outcome", "cause", "kept", "dropped", "code"),
    [
        (_answer("unreadable"), "unclear", "model_said_unclear", [], [], 0),
        (_answer("no_reason"), "no_reason", None, [], [], 0),
        (
            _answer("reasons", GOOD, BAD_SPAN, {"id": "format", "span": SPAN_FORMAT}),
            "reasons",
            None,
            [GOOD, {"id": "format", "span": SPAN_FORMAT}],
            [{"id": "format", "cause": "span_not_in_note"}],
            0,
        ),
        (
            _answer("reasons", UNKNOWN_ID),
            "failure",
            "unknown_reason",
            [],
            [{"id": "too-american-story", "cause": "unknown_reason"}],
            3,
        ),
        (
            _answer("reasons", BAD_SPAN),
            "failure",
            "span_not_in_note",
            [],
            [{"id": "format", "cause": "span_not_in_note"}],
            3,
        ),
        (
            _answer("reasons", UNKNOWN_ID, BAD_SPAN),
            "failure",
            "span_not_in_note+unknown_reason",
            [],
            [{"id": "too-american-story", "cause": "unknown_reason"}, {"id": "format", "cause": "span_not_in_note"}],
            3,
        ),
        (_answer("reasons"), "failure", "answer_inconsistent", [], [], 3),
        (_answer("no_reason", GOOD), "failure", "answer_inconsistent", [], [], 3),
        (_answer("unreadable", GOOD), "failure", "answer_inconsistent", [], [], 3),
    ],
)
def test_each_verdict_and_reasons_list_gives_its_outcome(
    make: Callable[..., Sorting],
    answer: dict[str, Any],
    outcome: str,
    cause: str | None,
    kept: list[dict[str, str]],
    dropped: list[dict[str, str]],
    code: int,
) -> None:
    sorting = make({NOTE: answer})
    assert sorting.sort() == code
    label = sorting.label(NOTE)
    assert (label["outcome"], label["cause"], label["reasons"], label["dropped"]) == (outcome, cause, kept, dropped)
    assert (_digest(NOTE) in sorting.cached_digests()) is (outcome != "failure")


@pytest.mark.parametrize(
    "bad", [_answer("reasons"), _answer("no_reason", GOOD), _answer("reasons", BAD_SPAN, UNKNOWN_ID)]
)
def test_an_inconsistent_or_wholly_dropped_note_is_not_cached_and_the_next_run_sends_it_again(
    make: Callable[..., Sorting], bad: dict[str, Any]
) -> None:
    other = "Не знаю, посмотрим позже."
    sorting = make({NOTE: bad, other: _answer("no_reason")})
    assert sorting.sort() == 3
    assert sorting.cached_digests() == {_digest(other)}
    sorting.model.answers[NOTE] = _answer("reasons", GOOD)
    sorting.model.requests.clear()
    assert sorting.sort() == 0
    assert [request["notes"] for request in sorting.model.requests] == [[NOTE]]
    assert sorting.label(NOTE)["reasons"] == [GOOD]
    assert sorting.cached_digests() == {_digest(other), _digest(NOTE)}


def test_the_schema_allows_only_the_catalogues_ids_and_the_prompt_version_ignores_the_catalogue(
    make: Callable[..., Sorting],
) -> None:
    sorting = make({NOTE: _answer("reasons", GOOD)})
    assert sorting.sort() == 0
    (request,) = sorting.model.requests
    schema = request["schema"]
    reason = schema["properties"]["items"]["items"]["properties"]["reasons"]["items"]["properties"]["id"]
    assert reason == {"type": "string", "enum": sorted(entry["id"] for entry in CATALOGUE_REASONS)}
    assert claude_output_schema(schema) == schema
    first = sorting.setup.run_info()
    extra = {**CATALOGUE_REASONS[0], "id": "self-help", "name_en": "Self-help", "name_ru": "Селф-хелп"}
    sorting.setup.write_catalogue([*CATALOGUE_REASONS, extra])
    sorting.model.requests.clear()
    assert sorting.sort() == 0
    (request,) = sorting.model.requests
    reason = request["schema"]["properties"]["items"]["items"]["properties"]["reasons"]["items"]["properties"]["id"]
    assert reason["enum"] == sorted([*(entry["id"] for entry in CATALOGUE_REASONS), "self-help"])
    second = sorting.setup.run_info()
    assert second["catalogue"]["version"] != first["catalogue"]["version"]
    assert second["prompt_version"] == first["prompt_version"] == reason_catalogue.sort_prompt_version()


@pytest.mark.parametrize(
    "first", [MISSING, _answer("reasons"), _answer("reasons", UNKNOWN_ID), {"verdict": "maybe", "reasons": []}]
)
def test_an_item_failure_is_sent_once_more_in_the_run_and_a_good_second_answer_is_labelled_and_cached(
    make: Callable[..., Sorting], capsys: pytest.CaptureFixture[str], first: dict[str, Any]
) -> None:
    other = "Не знаю, посмотрим позже."
    sorting = make({NOTE: [first, _answer("reasons", GOOD)], other: _answer("no_reason")})
    capsys.readouterr()
    assert sorting.sort() == 0
    assert "retried=1" in capsys.readouterr().out.splitlines()
    assert [sorted(request["notes"]) for request in sorting.model.requests] == [sorted([NOTE, other]), [NOTE]]
    assert sorting.label(NOTE)["reasons"] == [GOOD]
    assert _digest(NOTE) in sorting.cached_digests()
    cache = sorting.setup.run_info()["cache"]
    assert (cache["retried"], cache["calls_made"], cache["labelled_this_run"]) == (1, 2, 2)


def test_a_note_that_fails_twice_stays_a_failure_with_the_cause_of_its_last_attempt(
    make: Callable[..., Sorting],
) -> None:
    sorting = make({NOTE: [MISSING, _answer("unreadable", GOOD), _answer("reasons", GOOD)]})
    assert sorting.sort() == 3
    label = sorting.label(NOTE)
    assert (label["outcome"], label["cause"]) == ("failure", "answer_inconsistent")
    assert len(sorting.model.requests) == 2
    assert sorting.cached_digests() == set()
    sorting.model.requests.clear()
    assert sorting.sort() == 0
    assert sorting.label(NOTE)["reasons"] == [GOOD]


def test_the_notes_of_a_call_that_failed_as_a_whole_are_not_sent_again_in_the_run(
    make: Callable[..., Sorting], capsys: pytest.CaptureFixture[str]
) -> None:
    sorting = make({NOTE: _answer("reasons", GOOD)})
    sorting.model.failing = {NOTE}
    capsys.readouterr()
    assert sorting.sort() == 3
    assert "retried=0" in capsys.readouterr().out.splitlines()
    assert len(sorting.model.requests) == 1
    assert (sorting.label(NOTE)["outcome"], sorting.label(NOTE)["cause"]) == ("failure", "service_error")


def _many(count: int) -> list[str]:
    return [f"Заметка {index}: слишком американская история о бизнесе." for index in range(count)]


@pytest.mark.parametrize(("ceiling", "code", "cause"), [(3, 4, "missing_from_answer"), (4, 0, None)])
def test_the_retry_pass_counts_against_the_call_ceiling(
    make: Callable[..., Sorting], monkeypatch: pytest.MonkeyPatch, ceiling: int, code: int, cause: str | None
) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 2)
    monkeypatch.setattr(reason_catalogue, "MAX_CALLS_PER_RUN", ceiling)
    notes = _many(6)
    good = _answer("reasons", {"id": "too-american", "span": "слишком американская история"})
    answers: dict[str, Any] = {note: good for note in notes}
    answers[notes[0]] = [MISSING, good]
    sorting = make(answers)
    assert sorting.sort() == code
    run = sorting.setup.run_info()["cache"]
    assert run["calls_made"] == len(sorting.model.requests) == min(ceiling, 4)
    assert run["ceiling_reached"] is (code == 4)
    assert run["retried"] == (1 if code == 0 else 0)
    assert sorting.label(notes[0])["cause"] == cause


def _run_with_delays(make: Callable[..., Sorting], name: str, delay: Callable[[list[str]], float]) -> Sorting:
    notes = _many(30)
    span = {"id": "too-american", "span": "слишком американская история"}
    answers: dict[str, Any] = {}
    for index, note in enumerate(notes):
        answers[note] = [
            _answer("reasons", span),
            _answer("no_reason"),
            _answer("unreadable"),
            [MISSING, _answer("reasons", span)],
            [_answer("reasons"), _answer("no_reason", span)],
            _answer("reasons", BAD_SPAN),
        ][index % 6]
    sorting = make(answers, name)
    sorting.model.delay = delay
    assert sorting.sort() == 3
    return sorting


def test_labels_cache_calls_and_spend_do_not_depend_on_the_order_calls_finish_in(
    make: Callable[..., Sorting], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 2)
    order = sorted(_many(30), key=_digest)

    def rank(notes: list[str]) -> int:
        return min(order.index(note) for note in notes)

    early_first = _run_with_delays(make, "early", lambda notes: 0.01 + 0.002 * rank(notes))
    late_first = _run_with_delays(make, "late", lambda notes: 0.01 + 0.002 * (30 - rank(notes)))
    assert early_first.model.most_in_flight == late_first.model.most_in_flight == reason_catalogue.PARALLEL_CALLS
    assert early_first.model.finished != late_first.model.finished
    assert early_first.setup.labels() == late_first.setup.labels()

    def cache_set(sorting: Sorting) -> set[str]:
        return {json.dumps(line, sort_keys=True, ensure_ascii=False) for line in sorting.cache_lines()}

    assert cache_set(early_first) == cache_set(late_first)
    first, second = early_first.setup.run_info(), late_first.setup.run_info()
    assert first["cache"] == second["cache"]
    assert first["cache"]["calls_made"] == 15 + 8
    assert first["cache"]["retried"] == 15
    assert first["spend"] == second["spend"]
    assert first["spend"]["calls"] == 23
    assert first["spend"]["list_cost_usd"] == 23 * 0.125


def test_a_cache_line_written_under_another_prompt_version_is_not_reused(make: Callable[..., Sorting]) -> None:
    sorting = make({NOTE: _answer("reasons", GOOD)})
    assert sorting.sort() == 0
    path = sorting.setup.corpus.parent / reason_catalogue.CACHE_DIR_NAME / reason_catalogue.CACHE_FILE
    (line,) = sorting.cache_lines()
    old = {**line, "prompt_version": "0123456789abcdef", "label": {"outcome": "unclear", "cause": "unknown_reason"}}
    path.write_text(json.dumps(old, ensure_ascii=False) + "\n", encoding="utf-8")
    sorting.model.requests.clear()
    assert sorting.sort() == 0
    assert [request["notes"] for request in sorting.model.requests] == [[NOTE]]
    label = sorting.label(NOTE)
    assert (label["outcome"], label["reasons"]) == ("reasons", [GOOD])


def test_an_interrupt_starts_no_queued_call(make: Callable[..., Sorting], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 1)
    notes = _many(12)
    sorting = make({note: _answer("no_reason") for note in notes})
    first = sorted(notes, key=_digest)[0]
    sorting.model.interrupting = {first}
    sorting.model.delay = lambda sent: 0.0 if first in sent else 0.5
    with pytest.raises(KeyboardInterrupt):
        sorting.sort()
    # The command aborts the client and stops without waiting for the calls still running ...
    assert sorting.model.abort_calls == 1
    assert sorting.model.in_flight == reason_catalogue.PARALLEL_CALLS - 1
    _wait_until(lambda: sorting.model.in_flight == 0)
    # ... and once they end, no queued call has started.
    assert len(sorting.model.requests) == reason_catalogue.PARALLEL_CALLS


def test_only_an_interrupt_aborts_the_client(make: Callable[..., Sorting], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 1)
    notes = _many(6)
    sorting = make({note: _answer("no_reason") for note in notes})
    assert sorting.sort() == 0
    assert sorting.model.abort_calls == 0
    interrupted = make({note: _answer("no_reason") for note in notes}, name="two")
    interrupted.model.interrupting = set(notes)
    with pytest.raises(KeyboardInterrupt):
        interrupted.sort()
    assert interrupted.model.abort_calls == 1


class PausedConnections:
    """Connections for the real OpenCode Go client: the first pauses in ``connect()``, the second raises Ctrl-C there.

    The second waits until the first is connecting, so the interrupt reaches
    the command while a worker has not sent its request yet. Any later
    connection is refused, so no request ever leaves the test.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.made = 0
        self.connecting = threading.Event()
        self.release = threading.Event()
        self.requests: list[str] = []

    def __call__(self, host: str, timeout: float) -> Any:
        with self.lock:
            self.made += 1
            number = self.made
        return _PausedConnection(self, number)


class _PausedConnection:
    def __init__(self, connections: PausedConnections, number: int) -> None:
        self.connections = connections
        self.number = number
        self.sock = None

    def connect(self) -> None:
        if self.number == 1:
            self.connections.connecting.set()
            assert self.connections.release.wait(5), "the paused connection was never released"
        elif self.number == 2:
            assert self.connections.connecting.wait(5), "the first connection never started"
            raise KeyboardInterrupt
        else:
            raise ConnectionRefusedError

    def request(self, method: str, path: str, body: Any = None, headers: Any = None) -> None:
        with self.connections.lock:
            self.connections.requests.append(path)
        raise ConnectionResetError

    def getresponse(self) -> Any:
        raise ConnectionResetError

    def close(self) -> None:
        pass


def test_a_call_still_connecting_at_an_interrupt_sends_no_request(
    make: Callable[..., Sorting], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 1)
    notes = _many(2)
    sorting = make({note: _answer("no_reason") for note in notes})
    connections = PausedConnections()
    client = model_client.OpenCodeGoClient(connection_factory=connections, sleep=lambda seconds: None)
    monkeypatch.setattr(client, "_read_key", lambda: ("invented-key-0123456789", ""))
    sorting.setup.model = client  # type: ignore[assignment]
    returned: list[str] = []
    both_returned = threading.Event()
    call_batch = reason_catalogue.call_batch

    def watched(*args: Any) -> Any:
        try:
            return call_batch(*args)
        finally:
            with connections.lock:
                returned.append("call")
                if len(returned) == 2:
                    both_returned.set()

    monkeypatch.setattr(reason_catalogue, "call_batch", watched)
    with pytest.raises(KeyboardInterrupt):
        sorting.sort()
    # The worker still connecting goes on only after the interrupt reached the command.
    connections.release.set()
    assert both_returned.wait(5)
    assert connections.requests == []


def test_answers_finished_before_an_interrupt_reach_the_cache(
    make: Callable[..., Sorting], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reason_catalogue, "BATCH_SIZE", 1)
    notes = sorted(_many(6), key=_digest)
    first, second, third, running, *queued = notes
    sorting = make({note: _answer("no_reason") for note in notes})
    main_busy = threading.Event()
    still_running = threading.Event()
    sorting.model.held = {second: main_busy, third: main_busy, running: still_running}
    submitted: list[tuple[list[reason_catalogue.Note], concurrent.futures.Future[Any]]] = []

    class RecordingExecutor(concurrent.futures.ThreadPoolExecutor):
        def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
            future = super().submit(fn, *args, **kwargs)
            submitted.append((args[3], future))
            return future

    def future_of(note: str) -> concurrent.futures.Future[Any]:
        return next(future for batch, future in submitted if batch[0].note == note)

    judge_batch = reason_catalogue.judge_batch
    interrupts = [KeyboardInterrupt()]

    def interrupted_while_judging(catalogue: Any, batch: list[reason_catalogue.Note], result: Any) -> Any:
        if batch[0].note == first and interrupts:
            # Ctrl-C reaches the command while it handles the first answer and two more have come in.
            main_busy.set()
            concurrent.futures.wait([future_of(second), future_of(third)], timeout=5)
            assert future_of(second).done() and future_of(third).done()
            raise interrupts.pop()
        return judge_batch(catalogue, batch, result)

    monkeypatch.setattr(reason_catalogue, "ThreadPoolExecutor", RecordingExecutor)
    monkeypatch.setattr(reason_catalogue, "judge_batch", interrupted_while_judging)
    with pytest.raises(KeyboardInterrupt):
        sorting.sort()
    assert sorting.cached_digests() == {_digest(second), _digest(third)}
    # The call still running is not waited for, its answer is not cached and no queued call started.
    assert not future_of(running).done()
    still_running.set()
    future_of(running).result(timeout=5)
    assert sorting.cached_digests() == {_digest(second), _digest(third)}
    assert sorted(note for request in sorting.model.requests for note in request["notes"]) == sorted(notes[:4])

    sorting.model.requests.clear()
    assert sorting.sort() == 0
    sent = sorted(note for request in sorting.model.requests for note in request["notes"])
    assert sent == sorted([first, running, *queued])

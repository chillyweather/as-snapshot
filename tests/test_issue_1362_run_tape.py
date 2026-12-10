"""Issue #1362: a night's model calls recorded on a Run Tape.

The tape is tested through its interface (write, finish, read, take the next
answer for a question), the model client on each backend through its existing
seams (no process starts and no connection opens), and the weekly run through
its entry with a fixture night whose model calls go through the real client
to a fake runner.
"""

from __future__ import annotations

import io
import json
import subprocess
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from autoscout import model_client as model_client_module
from autoscout import run_tape as run_tape_module
from autoscout.codex_model_pin import CodexModelPin
from autoscout.codex_recovery import CodexCliExtractionAgent
from autoscout.config import validate_config
from autoscout.model_client import ClaudeApiClient
from autoscout.model_client import CodexCliClient
from autoscout.model_client import ModelCallResult
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelRequest
from autoscout.model_client import OpenCodeCliClient
from autoscout.model_client import OpenCodeGoClient
from autoscout.model_client import PriorExchange
from autoscout.model_client import model_call_question
from autoscout.model_client import recording_model_calls
from autoscout.run_tape import MODEL_CALL
from autoscout.run_tape import REASON_CALL_NOT_RECORDED
from autoscout.run_tape import REASON_CONFIG_INVALID
from autoscout.run_tape import REASON_DIRECTORY_UNWRITABLE
from autoscout.run_tape import REASON_RECORD_WRITE_FAILED
from autoscout.run_tape import REFUSED_FORMAT_VERSION
from autoscout.run_tape import RUN_TAPE_STAGE
from autoscout.run_tape import START_FIRST
from autoscout.run_tape import START_RESTART_ON_UPDATED_CODE
from autoscout.run_tape import START_SECOND_ATTEMPT
from autoscout.run_tape import STATUS_INCOMPLETE
from autoscout.run_tape import STATUS_UNTAPED
from autoscout.run_tape import TAPE_DIRECTORY
from autoscout.run_tape import TAPE_FORMAT_VERSION
from autoscout.run_tape import RunTapeRecorder
from autoscout.run_tape import TapeReader
from autoscout.run_tape import TapeRefused
from autoscout.run_tape import TapeWriteError
from autoscout.run_tape import TapeWriter
from autoscout.run_tape import open_tape
from autoscout.run_tape import open_tape_for_writing
from autoscout.toolchain_preflight import STAGE_ZERO_NAME
from autoscout.weekly_workflow import ENVIRONMENT_UPDATED_ENV
from autoscout.weekly_workflow import RESTARTED_ENV
from autoscout.weekly_workflow import WeeklyWorkflowResult
from autoscout.weekly_workflow import deterministic_adapters
from autoscout.weekly_workflow import run_weekly_workflow
from tests.run_tape_support import needs_vcr

REPOSITORY = Path(__file__).resolve().parents[1]
SENT = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)


def _save(writer: TapeWriter, question: dict[str, Any], answer: dict[str, Any], **extra: Any) -> None:
    values: dict[str, Any] = {"stage": "codex", "purpose": "extraction", "sent_at": SENT, "seconds": 1.5}
    values.update(extra)
    writer.save(MODEL_CALL, question, answer, **values)


def _shelf_size(directory: Path) -> int:
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file())


# -- The tape --------------------------------------------------------------------------


def test_an_answer_saved_is_found_by_its_question_and_not_by_its_position(tmp_path: Path) -> None:
    writer = open_tape_for_writing(tmp_path, "night", {})
    _save(writer, {"prompt": "first"}, {"text": "one"})
    _save(writer, {"prompt": "second"}, {"text": "two"}, stage="enrichment", purpose="description", seconds=0.25)
    writer.finish(complete=True)

    tape = open_tape(writer.directory)
    second = tape.next_answer(MODEL_CALL, {"prompt": "second"})
    first = tape.next_answer(MODEL_CALL, {"prompt": "first"})

    assert second is not None and second.answer == {"text": "two"}
    assert (second.stage, second.purpose, second.sent_at, second.seconds) == ("enrichment", "description", SENT, 0.25)
    assert first is not None and first.answer == {"text": "one"}
    assert tape.next_answer(MODEL_CALL, {"prompt": "third"}) is None
    assert tape.next_answer("web", {"prompt": "first"}) is None
    assert tape.complete


def test_identical_questions_are_answered_in_the_order_recorded(tmp_path: Path) -> None:
    writer = open_tape_for_writing(tmp_path, "night", {})
    for attempt in range(3):
        _save(writer, {"prompt": "ask again"}, {"attempt": attempt})
    writer.finish(complete=True)

    tape = open_tape(writer.directory)
    answers = [tape.next_answer(MODEL_CALL, {"prompt": "ask again"}) for _ in range(4)]

    assert [answer.answer["attempt"] if answer else None for answer in answers] == [0, 1, 2, None]


def test_where_a_call_ran_does_not_change_its_question(tmp_path: Path) -> None:
    writer = open_tape_for_writing(tmp_path, "night", {})
    _save(writer, {"prompt": "p", "local": {"working_dir": "/tmp/a"}}, {"answer": 1})
    writer.finish(complete=True)

    found = open_tape(writer.directory).next_answer(MODEL_CALL, {"prompt": "p", "local": {"working_dir": "/tmp/b"}})

    assert found is not None and found.question["local"] == {"working_dir": "/tmp/a"}


def test_every_value_comes_back_as_it_was_saved(tmp_path: Path) -> None:
    long_text = "a long prompt " * 100
    question = {"prompt": long_text, "follows": {"request": {"prompt": long_text}, "answer": long_text}, "empty": {}}
    answer = {"payload": {"$blob": "not a reference", "nested": [long_text, None, 1.5, True]}, "text": "ж" * 300}
    writer = open_tape_for_writing(tmp_path, "night", {})
    _save(writer, question, answer)
    writer.finish(complete=True)

    found = open_tape(writer.directory).next_answer(MODEL_CALL, question)

    assert found is not None and (found.question, found.answer) == (question, answer)


def test_a_repeated_long_prompt_is_stored_once(tmp_path: Path) -> None:
    prompt = "".join(f"line {index} of a long extraction prompt\n" for index in range(2000))
    writer = open_tape_for_writing(tmp_path, "night", {})
    for attempt in range(50):
        _save(writer, {"prompt": prompt}, {"attempt": attempt})
    writer.finish(complete=True)

    # Fifty copies would be over 3 MB; one compressed copy is a few kilobytes.
    assert _shelf_size(writer.directory) < 40_000
    assert len(open_tape(writer.directory).calls) == 50


def test_a_tape_of_another_format_version_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_tape_module, "TAPE_FORMAT_VERSION", TAPE_FORMAT_VERSION + 1)
    writer = open_tape_for_writing(tmp_path, "night", {})
    writer.finish(complete=True)
    monkeypatch.undo()

    with pytest.raises(TapeRefused) as refused:
        open_tape(writer.directory)

    assert refused.value.reason_code == REFUSED_FORMAT_VERSION


def test_recording_from_several_threads_loses_nothing(tmp_path: Path) -> None:
    writer = open_tape_for_writing(tmp_path, "night", {})
    threads, calls = 8, 40
    prompt = "shared prompt text " * 30

    def record(thread: int) -> None:
        for index in range(calls):
            _save(writer, {"prompt": prompt, "thread": thread}, {"index": index, "text": f"{prompt}{thread}-{index}"})

    with ThreadPoolExecutor(max_workers=threads) as pool:
        list(pool.map(record, range(threads)))
    writer.finish(complete=True)

    tape = open_tape(writer.directory)
    assert tape.complete
    assert len(tape.calls) == threads * calls
    assert tape.manifest["stage_counts"] == {"codex": {MODEL_CALL: threads * calls}}
    for thread in range(threads):
        answers = [tape.next_answer(MODEL_CALL, {"prompt": prompt, "thread": thread}) for _ in range(calls)]
        assert [answer.answer["index"] if answer else None for answer in answers] == list(range(calls))


def test_a_tape_that_was_never_finished_reads_as_incomplete_with_its_records(tmp_path: Path) -> None:
    writer = open_tape_for_writing(tmp_path, "night", {"operation_id": "op"})
    _save(writer, {"prompt": "before the crash"}, {"text": "kept"})
    # The start dies here: the writer is never finished.

    tape = open_tape(writer.directory)

    assert not tape.complete
    found = tape.next_answer(MODEL_CALL, {"prompt": "before the crash"})
    assert found is not None and found.answer == {"text": "kept"}


def test_a_tape_finished_as_incomplete_reads_as_incomplete(tmp_path: Path) -> None:
    writer = open_tape_for_writing(tmp_path, "night", {})
    _save(writer, {"prompt": "p"}, {"text": "t"})
    writer.finish(complete=False)

    assert not open_tape(writer.directory).complete


def test_two_starts_of_one_night_never_share_a_directory(tmp_path: Path) -> None:
    first = open_tape_for_writing(tmp_path, "2026-12-07_start", {})
    second = open_tape_for_writing(tmp_path, "2026-12-07_start", {})

    assert first.directory != second.directory


def test_a_value_that_cannot_be_stored_is_refused_without_breaking_the_tape(tmp_path: Path) -> None:
    writer = open_tape_for_writing(tmp_path, "night", {})
    with pytest.raises(TapeWriteError):
        _save(writer, {"prompt": "p"}, {"value": object()})
    _save(writer, {"prompt": "q"}, {"text": "t"})
    writer.finish(complete=True)

    tape = open_tape(writer.directory)
    assert [call.question for call in tape.calls] == [{"prompt": "q"}]


# -- The recorder ----------------------------------------------------------------------


def _recorder(shelf: Path, **kwargs: Any) -> RunTapeRecorder:
    values: dict[str, Any] = {
        "start": {"kind": START_FIRST},
        "facts": lambda: {"code_commit": "c0de"},
        "initial_stage": STAGE_ZERO_NAME,
    }
    values.update(kwargs)
    return RunTapeRecorder(shelf, **values)


def _read(recorder: RunTapeRecorder) -> TapeReader:
    assert recorder.directory is not None
    return open_tape(recorder.directory)


def test_the_recorder_creates_no_tape_until_it_has_something_to_record(tmp_path: Path) -> None:
    recorder = _recorder(tmp_path / "shelf")
    recorder.close(complete=True)

    assert not (tmp_path / "shelf").exists()
    assert recorder.drain_problems() == []


def test_an_unwritable_shelf_leaves_the_night_untaped_with_one_reason(tmp_path: Path) -> None:
    shelf = tmp_path / "shelf"
    shelf.write_text("a file where the shelf should be", encoding="utf-8")
    recorder = _recorder(shelf)

    recorder.enter_stage("capture")
    recorder.save_model_call({"prompt": "p"}, {"text": "t"}, purpose="extraction", sent_at=SENT, seconds=1.0)
    recorder.save_model_call({"prompt": "q"}, {"text": "t"}, purpose="extraction", sent_at=SENT, seconds=1.0)
    recorder.close(complete=True)

    problems = recorder.drain_problems()
    assert [(problem.status, problem.reason_code) for problem in problems] == [
        (STATUS_UNTAPED, REASON_DIRECTORY_UNWRITABLE)
    ]
    assert recorder.directory is None


def test_a_call_the_client_could_not_describe_makes_the_tape_incomplete(tmp_path: Path) -> None:
    recorder = _recorder(tmp_path)
    recorder.save_model_call({"prompt": "p"}, {"text": "t"}, purpose="extraction", sent_at=SENT, seconds=1.0)
    recorder.lost_model_call()
    recorder.close(complete=True)

    assert [problem.status for problem in recorder.drain_problems()] == [STATUS_INCOMPLETE]
    assert not _read(recorder).complete


# -- The model client, on each backend -------------------------------------------------


def _codex_runner(answer: dict[str, Any]) -> Callable[..., Any]:
    def runner(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        response = Path(command[command.index("--output-last-message") + 1])
        response.write_text(json.dumps(answer), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="codex stdout", stderr="session id: 1234")

    return runner


def _request(tmp_path: Path, **overrides: Any) -> ModelRequest:
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "capture.json").write_text('{"html": "<p>a page</p>"}', encoding="utf-8")
    values: dict[str, Any] = {
        "prompt": "Read capture.json and extract the books.",
        "response_path": work / "response.json",
        "model": "a-model",
        "reasoning_effort": "high",
        "working_dir": work,
        "input_files": ("capture.json",),
        "purpose": "extraction",
    }
    values.update(overrides)
    return ModelRequest(**values)


def _taped_run(tmp_path: Path, backend: str, call: Callable[[], ModelCallResult]) -> tuple[ModelCallResult, Any]:
    recorder = _recorder(tmp_path / "shelf")
    recorder.enter_stage("codex")
    before = datetime.now(UTC)
    with recording_model_calls(recorder):
        result = call()
    recorder.close(complete=True)
    assert recorder.drain_problems() == []
    return result, (_read(recorder), before)


def _assert_taped(tape: TapeReader, before: datetime, backend: str, request: ModelRequest, result: Any) -> None:
    taped = tape.next_answer(MODEL_CALL, model_call_question(backend, request))
    assert taped is not None
    assert taped.answer["status"] == result.status.value
    assert taped.answer["payload"] == result.payload
    assert taped.answer["failure"] == result.failure.value
    assert taped.answer["response_file"] == {"text": request.response_path.read_text(encoding="utf-8")}
    assert taped.question["backend"] == backend
    assert (taped.stage, taped.purpose) == ("codex", "extraction")
    assert before <= taped.sent_at <= datetime.now(UTC)
    assert taped.seconds >= 0
    assert tape.complete


def test_a_codex_cli_call_is_on_the_tape_with_its_answer_its_file_and_its_timing(tmp_path: Path) -> None:
    request = _request(tmp_path)
    runner = _codex_runner({"entries": [{"title": "A Book"}]})

    result, (tape, before) = _taped_run(
        tmp_path, "codex-cli", lambda: CodexCliClient().run(request, timeout=30, runner=runner)
    )

    assert result.status is ModelCallStatus.ANSWERED
    _assert_taped(tape, before, "codex-cli", request, result)
    taped = tape.calls[0]
    assert (taped.answer["stdout"], taped.answer["stderr"]) == ("codex stdout", "session id: 1234")
    assert taped.question["input_files"][0]["name"] == "capture.json"
    assert len(taped.question["input_files"][0]["sha256"]) == 64


def test_a_failed_codex_cli_call_is_an_answer_like_any_other(tmp_path: Path) -> None:
    request = _request(tmp_path)

    def failing(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, stdout="", stderr="usage limit reached")

    recorder = _recorder(tmp_path / "shelf")
    with recording_model_calls(recorder):
        result = CodexCliClient().run(request, timeout=30, runner=failing)
    recorder.close(complete=True)

    taped = _read(recorder).next_answer(MODEL_CALL, model_call_question("codex-cli", request))
    assert taped is not None
    assert (taped.answer["status"], taped.answer["returncode"]) == ("exit_nonzero", 1)
    assert taped.answer["failure"] == result.failure.value == "usage_limit"
    assert taped.answer["response_file"] is None


def test_extraction_that_supervises_codex_itself_records_its_call(tmp_path: Path) -> None:
    request = _request(tmp_path, purpose="extraction")
    agent = CodexCliExtractionAgent(model_pin=CodexModelPin("a-model", "high", "test"))

    def supervised(command: list[str], isolated: Path, response_path: Path, timeout: float) -> tuple[int, str]:
        response_path.write_text('{"entries": []}', encoding="utf-8")
        return 0, ""

    agent._run_codex = supervised  # type: ignore[method-assign]
    recorder = _recorder(tmp_path / "shelf")
    with recording_model_calls(recorder):
        returncode, _stderr = agent._run_taped_codex(
            CodexCliClient(), request, request.working_dir, request.response_path, 30.0
        )
    recorder.close(complete=True)

    assert returncode == 0
    taped = _read(recorder).next_answer(MODEL_CALL, model_call_question("codex-cli", request))
    assert taped is not None
    assert (taped.answer["status"], taped.answer["payload"]) == ("answered", {"entries": []})


class _FakeResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._body = json.dumps(body).encode("utf-8")

    def getheader(self, name: str, default: Any = None) -> Any:
        return default

    def read(self, amount: int | None = None) -> bytes:
        size = len(self._body) if amount is None else amount
        chunk, self._body = self._body[:size], self._body[size:]
        return chunk

    def close(self) -> None:
        pass


class _FakeConnection:
    """Stands in for ``http.client.HTTPSConnection``: nothing is opened."""

    def __init__(self, response: _FakeResponse) -> None:
        self._response = response

    def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
        pass

    def getresponse(self) -> _FakeResponse:
        return self._response

    def close(self) -> None:
        pass


def _message(text: str) -> _FakeResponse:
    return _FakeResponse(
        200,
        {
            "model": "a-model",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    )


@pytest.mark.parametrize(
    ("client_class", "backend", "key_name", "key_attribute"),
    [
        (ClaudeApiClient, "claude-api", "ANTHROPIC_API_KEY", "CLAUDE_KEY_FILE"),
        (OpenCodeGoClient, "opencode-go", "OPENCODE_API_KEY", "OPENCODE_KEY_FILE"),
    ],
)
def test_an_api_call_is_on_the_tape_with_its_answer_its_file_and_its_timing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client_class: type[ClaudeApiClient],
    backend: str,
    key_name: str,
    key_attribute: str,
) -> None:
    key_file = tmp_path / "key.env"
    key_file.write_text(f"{key_name}=sentinel-key-0123456789\n", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.setattr(model_client_module, key_attribute, key_file)
    first = _request(tmp_path / "first")
    request = _request(tmp_path, follows=PriorExchange(first, '{"entries": []}'))
    client = client_class(connection_factory=lambda host, timeout: _FakeConnection(_message('{"entries": [1]}')))

    result, (tape, before) = _taped_run(tmp_path, backend, lambda: client.run(request, timeout=30))

    assert result.status is ModelCallStatus.ANSWERED
    _assert_taped(tape, before, backend, request, result)
    taped = tape.calls[0]
    assert taped.answer["usage"]["input"] == 10
    assert taped.question["follows"]["request"]["prompt"] == first.prompt
    assert "sentinel-key" not in json.dumps([taped.question, taped.answer])


class _FakeProcess:
    """Stands in for the ``opencode`` process: its output is already written, and it has ended."""

    pid = -1

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.stdout = io.BytesIO(b"".join(json.dumps(event).encode("utf-8") + b"\n" for event in events))
        self.stderr = io.BytesIO(b"")

    def wait(self, timeout: float | None = None) -> int:
        return 0

    def kill(self) -> None:
        pass


class _FakeProxy:
    url = "http://127.0.0.1:9"

    def __init__(self) -> None:
        self.refusals: list[str] = []

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


def test_an_opencode_cli_call_is_on_the_tape_with_its_answer_its_file_and_its_timing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = str(tmp_path / "opencode")
    monkeypatch.setitem(model_client_module._OPENCODE_VERSIONS, binary, "2.4.2")
    # The fake process has no process group to kill.
    monkeypatch.setattr(model_client_module, "_kill_group", lambda process: None)
    events = [
        {"type": "text", "part": {"messageID": "m", "text": '{"resolved": true}'}},
        {"type": "step_finish", "part": {"tokens": {"input": 3, "output": 2, "reasoning": 0}, "cost": 0.0}},
    ]
    client = OpenCodeCliClient(
        binary=binary, popen=lambda *args, **kwargs: _FakeProcess(events), proxy_factory=_FakeProxy
    )
    request = _request(tmp_path, isolated=True)

    result, (tape, before) = _taped_run(tmp_path, "opencode-cli", lambda: client.run(request, timeout=30))

    assert result.status is ModelCallStatus.ANSWERED
    _assert_taped(tape, before, "opencode-cli", request, result)


def test_with_no_recorder_open_nothing_is_written_and_run_is_unchanged(tmp_path: Path) -> None:
    runner = _codex_runner({"entries": []})
    request = _request(tmp_path)
    untaped = CodexCliClient().run(request, timeout=30, runner=runner)
    recorder = _recorder(tmp_path / "shelf")
    with recording_model_calls(recorder):
        taped = CodexCliClient().run(request, timeout=30, runner=runner)
    after = CodexCliClient().run(request, timeout=30, runner=runner)
    recorder.close(complete=True)

    assert untaped == taped == after
    assert len(_read(recorder).calls) == 1


def test_a_recorder_that_fails_never_reaches_the_caller(tmp_path: Path) -> None:
    class Broken:
        def save_model_call(self, *args: Any, **kwargs: Any) -> None:
            raise RuntimeError("the recorder broke")

        def lost_model_call(self) -> None:
            raise RuntimeError("the recorder broke")

    request = _request(tmp_path)
    runner = _codex_runner({"entries": []})
    expected = CodexCliClient().run(request, timeout=30, runner=runner)
    with recording_model_calls(Broken()):
        result = CodexCliClient().run(request, timeout=30, runner=runner)

    assert result == expected


class _CallBroke(Exception):
    """An exception no client turns into a result."""


def _raising_runner(command: list[str], **kwargs: Any) -> Any:
    raise _CallBroke("the runner broke")


def _raising_connection(host: str, timeout: float) -> Any:
    raise _CallBroke("the connection factory broke")


def _raising_calls(tmp_path: Path) -> list[Callable[[], Any]]:
    request = _request(tmp_path)
    agent = CodexCliExtractionAgent(model_pin=CodexModelPin("a-model", "high", "test"))

    def supervised(command: list[str], isolated: Path, response_path: Path, timeout: float) -> tuple[int, str]:
        raise _CallBroke("the supervised process broke")

    agent._run_codex = supervised  # type: ignore[method-assign]
    return [
        lambda: CodexCliClient().run(request, timeout=30, runner=_raising_runner),
        lambda: ClaudeApiClient(connection_factory=_raising_connection).run(
            _request(tmp_path, model="claude-haiku-5-5", reasoning_effort="medium"), timeout=30
        ),
        lambda: agent._run_taped_codex(CodexCliClient(), request, tmp_path / "work", request.response_path, 30.0),
    ]


@pytest.mark.parametrize("call", [0, 1, 2], ids=["codex-cli", "claude-api", "supervised-codex"])
def test_a_call_that_raises_propagates_unchanged_and_leaves_the_tape_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: int
) -> None:
    key_file = tmp_path / "claude.env"
    key_file.write_text("ANTHROPIC_API_KEY=sentinel-key-0123456789\n", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.setattr(model_client_module, "CLAUDE_KEY_FILE", key_file)
    raising = _raising_calls(tmp_path)[call]
    recorder = _recorder(tmp_path / "shelf")
    recorder.save_model_call({"prompt": "an earlier call"}, {"text": "t"}, purpose="x", sent_at=SENT, seconds=1.0)

    with recording_model_calls(recorder), pytest.raises(_CallBroke) as raised:
        raising()
    recorder.close(complete=True)

    assert raised.value.args[0].endswith("broke")
    assert [(problem.status, problem.reason_code) for problem in recorder.drain_problems()] == [
        (STATUS_INCOMPLETE, REASON_CALL_NOT_RECORDED)
    ]
    assert not _read(recorder).complete


@pytest.mark.parametrize("call", [0, 1, 2], ids=["codex-cli", "claude-api", "supervised-codex"])
def test_with_no_recorder_open_a_call_that_raises_propagates_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: int
) -> None:
    key_file = tmp_path / "claude.env"
    key_file.write_text("ANTHROPIC_API_KEY=sentinel-key-0123456789\n", encoding="utf-8")
    key_file.chmod(0o600)
    monkeypatch.setattr(model_client_module, "CLAUDE_KEY_FILE", key_file)

    with pytest.raises(_CallBroke):
        _raising_calls(tmp_path)[call]()

    assert not (tmp_path / "shelf").exists()


# -- The weekly run --------------------------------------------------------------------

SOURCES = ("First Source", "Second Source")


def _slug(name: str) -> str:
    return name.lower().replace(" ", "-")


def _fixture_config(directory: Path, run_tape: Any = None) -> Path:
    sources = []
    for name in SOURCES:
        url = f"https://example.test/{_slug(name)}"
        capture = directory / f"{_slug(name)}-capture.json"
        html = f'<html><body><a href="{url}/book">A Book From {name}</a> by An Author</body></html>'
        capture.write_text(json.dumps({"source_url": url, "html": html}), encoding="utf-8")
        sources.append(
            {
                "name": name,
                "family": "award",
                "url": url,
                "access_status": "open",
                "extraction_method": "codex-extraction-replay",
                "check_frequency": "weekly",
                "language": "en",
                "source_page_fixture_file": capture.name,
                "extraction_response_file": f"{_slug(name)}-extraction.json",
            }
        )
    config: dict[str, Any] = {
        "run_date": "2026-07-13",
        "readiness_purpose": "recurring-weekly",
        "editor_row_target": 100,
        "pilot_row_min": 100,
        "pilot_row_max": 100,
        "pilot_mode": True,
        "sources": sources,
    }
    if run_tape is not None:
        config["run_tape"] = run_tape
    path = directory / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


def _answer_for(prompt: str) -> dict[str, Any]:
    if prompt == "Return OK":
        return {"ok": True}
    name = next(name for name in SOURCES if name in prompt)
    return {
        "entries": [
            {
                "title": f"A Book From {name}",
                "primary_authors": ["An Author"],
                "source_url": f"https://example.test/{_slug(name)}/book",
                "evidence_url": f"https://example.test/{_slug(name)}/book",
                "evidence_note": "Shortlisted.",
                "candidate_category": "popular science",
                "signal_type": "award shortlist",
                "signal_strength": "shortlist",
            }
        ]
    }


def _fake_codex(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """The Codex process, replaced: it writes the answer its prompt asks for."""
    response = Path(command[command.index("--output-last-message") + 1])
    response.write_text(json.dumps(_answer_for(command[-1])), encoding="utf-8")
    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


class _ModelExtraction:
    """Extraction through the real Codex CLI client, on bounded workers as in production."""

    def fulfill(
        self,
        output_dir: Path,
        *,
        extraction_budget_seconds: float | None = None,
        source_urls: set[str] | None = None,
    ) -> dict[str, Any]:
        worklist = json.loads((output_dir / "codex-extraction-worklist.json").read_text(encoding="utf-8"))
        items = [item for item in worklist["work_items"] if source_urls is None or item["source_url"] in source_urls]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda item: self._extract(output_dir, item), items))
        return {"status": "ok", "ready_items": len(items), "total_items": len(items)}

    def fulfill_additional(
        self, output_dir: Path, *, source_urls: set[str], extraction_budget_seconds: float
    ) -> dict[str, Any]:
        return self.fulfill(output_dir, extraction_budget_seconds=extraction_budget_seconds, source_urls=source_urls)

    def _extract(self, output_dir: Path, item: dict[str, Any]) -> None:
        work = output_dir.parent / "extraction-work" / _slug(str(item["source_name"]))
        work.mkdir(parents=True, exist_ok=True)
        request = ModelRequest(
            prompt=f"Extract the books of {item['source_name']} from capture.json.",
            response_path=work / "response.json",
            model="a-model",
            reasoning_effort="high",
            working_dir=work,
            input_files=("capture.json",),
            purpose="extraction",
        )
        (work / "capture.json").write_text(json.dumps(item["source_url"]), encoding="utf-8")
        result = CodexCliClient().run(request, timeout=30, runner=_fake_codex)
        assert result.status is ModelCallStatus.ANSWERED
        artifact = {
            "source_name": item["source_name"],
            "source_url": item["source_url"],
            "operation_id": item["operation_id"],
            "capture_sha256": item["capture_sha256"],
            "entries": result.payload["entries"],
        }
        (output_dir / str(item["expected_extraction_file"])).write_text(json.dumps(artifact), encoding="utf-8")


def _stage_zero_probe(directory: Path) -> Callable[[], dict[str, Any]]:
    def probe() -> dict[str, Any]:
        directory.mkdir(parents=True, exist_ok=True)
        request = ModelRequest(
            prompt="Return OK", response_path=directory / "response.json", purpose="stage_zero_probe"
        )
        result = CodexCliClient().run(request, timeout=10, runner=_fake_codex)
        healthy = result.status is ModelCallStatus.ANSWERED and result.payload == {"ok": True}
        return {
            "status": "pass" if healthy else "fail",
            "reason_code": "codex_healthy" if healthy else "codex_exec_failed",
            "message": "Offline fixture probe.",
            "model": "a-model",
            "cli_version": "test",
            "detail": {},
        }

    return probe


def _fixture_night(root: Path, run_tape: Any = None) -> tuple[WeeklyWorkflowResult, Path]:
    """Run the fixture night in *root*; return its result and its run directory."""
    root.mkdir(parents=True, exist_ok=True)
    config = _fixture_config(root, run_tape)
    output_dir = root / "run"
    adapters = deterministic_adapters()
    adapters.codex = _ModelExtraction()
    adapters.stage_zero_codex_probe = _stage_zero_probe(root / "stage-zero")
    adapters.run_tape_root = root / "repository"
    return run_weekly_workflow(config, output_dir, adapters=adapters), output_dir


def _tapes(root: Path) -> list[Path]:
    shelf = root / "repository" / TAPE_DIRECTORY
    return sorted(path for path in shelf.iterdir()) if shelf.exists() else []


def _tape_problems(result: WeeklyWorkflowResult) -> list[tuple[str, str]]:
    return [(entry["status"], entry["reason_code"]) for entry in result.log if entry.get("stage") == RUN_TAPE_STAGE]


# Written by every run with its own times and paths, so never byte-equal between two runs.
_RUN_SPECIFIC = {"workflow-log.json", "progress-snapshot.json", "kirkus-progress-snapshot.json"}


# The fields that hold a measured duration, by artifact: two runs of one night differ in them by the
# machine's load alone (a fake call rounds to 0.0 or 0.001 seconds), so they are compared as present or
# absent, never by value. Everything else in these artifacts is compared.
_LATENCY = (("call_latency", "median_seconds"), ("call_latency", "max_seconds"))
_MEASURED_TIMES: dict[str, tuple[tuple[str, ...], ...]] = {
    "description-adjudication-stage.json": _LATENCY,
    "grounded-description-stage.json": _LATENCY,
    "run-summary.json": tuple(
        ("description_call_latency", stage, field)
        for stage in ("synthesis", "adjudication")
        for field in ("median_seconds", "max_seconds")
    ),
}


def _without_measured_times(name: str, data: bytes) -> bytes:
    fields = _MEASURED_TIMES.get(name)
    if not fields:
        return data
    document = json.loads(data)
    for *parents, field in fields:
        holder = document
        for parent in parents:
            holder = holder.get(parent) if isinstance(holder, dict) else None
        if isinstance(holder, dict) and holder.get(field) is not None:
            holder[field] = "measured"
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")


def _run_artifacts(output_dir: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(output_dir)): _without_measured_times(path.name, path.read_bytes())
        for path in sorted(output_dir.rglob("*"))
        if path.is_file() and path.name not in _RUN_SPECIFIC
    }


def _differing(first: dict[str, bytes], second: dict[str, bytes]) -> list[str]:
    return sorted(name for name in set(first) | set(second) if first.get(name) != second.get(name))


@pytest.fixture(scope="module")
def untaped_night(tmp_path_factory: pytest.TempPathFactory) -> tuple[WeeklyWorkflowResult, dict[str, bytes]]:
    result, output_dir = _fixture_night(tmp_path_factory.mktemp("night") / "untaped")
    return result, _run_artifacts(output_dir)


@needs_vcr
def test_recording_is_neutral_the_taped_night_leaves_identical_artifacts(
    tmp_path: Path, untaped_night: tuple[WeeklyWorkflowResult, dict[str, bytes]]
) -> None:
    untaped, untaped_artifacts = untaped_night
    taped, output_dir = _fixture_night(tmp_path / "taped", {"record": True})

    assert taped.outcome == untaped.outcome
    assert taped.review_available
    assert _tape_problems(taped) == []
    artifacts = _run_artifacts(output_dir)
    candidates = json.loads(artifacts["scouting-candidates.json"])
    assert sorted(candidate["title"] for candidate in candidates) == [f"A Book From {name}" for name in SOURCES]
    assert _differing(untaped_artifacts, artifacts) == []
    # The calls the night made really reached the recorder.
    (tape_dir,) = _tapes(tmp_path / "taped")
    tape = open_tape(tape_dir)
    assert tape.complete
    assert sorted(call.purpose for call in tape.calls) == ["extraction", "extraction", "stage_zero_probe"]


@needs_vcr
def test_a_taped_night_leaves_a_manifest_and_every_call_with_its_answer(tmp_path: Path) -> None:
    result, _output_dir = _fixture_night(tmp_path, {"record": True})

    (tape_dir,) = _tapes(tmp_path)
    tape = open_tape(tape_dir)
    manifest = tape.manifest
    assert manifest["format_version"] == TAPE_FORMAT_VERSION
    assert manifest["complete"] is True
    assert len(manifest["code_commit"]) == 40
    assert manifest["state_commit"] == ""  # the fixture's repository is not a Git checkout
    assert len(manifest["config_sha256"]) == 64
    assert set(manifest["model_pins"]) == {"extraction", "description", "adjudication"}
    assert datetime.fromisoformat(manifest["started_at"]).tzinfo is not None
    assert manifest["operation_date"] == "2000-01-01"
    assert manifest["operation_id"]
    assert manifest["start"] == {
        "kind": START_FIRST,
        "second_attempt": False,
        "restarted_on_updated_code": False,
        "last_passed_code": False,
    }
    assert manifest["calls"] == 3
    assert manifest["stage_counts"] == {STAGE_ZERO_NAME: {MODEL_CALL: 1}, "codex": {MODEL_CALL: 2}}
    for name in SOURCES:
        call = next(call for call in tape.calls if name in call.question["prompt"])
        assert call.answer["payload"] == _answer_for(call.question["prompt"])
        assert json.loads(call.answer["response_file"]["text"]) == call.answer["payload"]
    assert result.review_available


@needs_vcr
def test_a_restart_on_updated_code_is_named_in_the_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(RESTARTED_ENV, "1")
    monkeypatch.delenv(ENVIRONMENT_UPDATED_ENV, raising=False)
    _fixture_night(tmp_path, {"record": True})

    (tape_dir,) = _tapes(tmp_path)
    start = open_tape(tape_dir).manifest["start"]
    assert (start["kind"], start["restarted_on_updated_code"]) == (START_RESTART_ON_UPDATED_CODE, True)
    assert START_SECOND_ATTEMPT != start["kind"]


@pytest.mark.parametrize("run_tape", [None, {"record": False}, {}])
def test_with_the_flag_off_or_absent_no_tape_directory_is_created(tmp_path: Path, run_tape: Any) -> None:
    result, _output_dir = _fixture_night(tmp_path, run_tape)

    assert not (tmp_path / "repository").exists()
    assert _tape_problems(result) == []


@needs_vcr
def test_an_unwritable_tape_directory_leaves_the_same_run_result_and_a_reason_in_the_log(
    tmp_path: Path, untaped_night: tuple[WeeklyWorkflowResult, dict[str, bytes]]
) -> None:
    untaped, untaped_artifacts = untaped_night
    shelf = tmp_path / "repository" / TAPE_DIRECTORY
    shelf.parent.mkdir(parents=True)
    shelf.write_text("a file where the tape directory should be", encoding="utf-8")

    result, output_dir = _fixture_night(tmp_path, {"record": True})

    assert result.outcome == untaped.outcome
    assert _differing(untaped_artifacts, _run_artifacts(output_dir)) == []
    assert _tape_problems(result) == [(STATUS_UNTAPED, REASON_DIRECTORY_UNWRITABLE)]


@needs_vcr
def test_a_recorder_failure_in_the_middle_of_the_night_leaves_the_same_result_and_an_incomplete_tape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    untaped_night: tuple[WeeklyWorkflowResult, dict[str, bytes]],
) -> None:
    untaped, untaped_artifacts = untaped_night
    save = TapeWriter.save
    saved = threading.Semaphore(1)

    def failing_after_the_first(self: TapeWriter, *args: Any, **kwargs: Any) -> None:
        if not saved.acquire(blocking=False):
            raise TapeWriteError(REASON_RECORD_WRITE_FAILED)
        save(self, *args, **kwargs)

    monkeypatch.setattr(TapeWriter, "save", failing_after_the_first)
    result, output_dir = _fixture_night(tmp_path, {"record": True})

    assert result.outcome == untaped.outcome
    assert _differing(untaped_artifacts, _run_artifacts(output_dir)) == []
    assert _tape_problems(result) == [(STATUS_INCOMPLETE, REASON_RECORD_WRITE_FAILED)]
    (tape_dir,) = _tapes(tmp_path)
    assert not open_tape(tape_dir).complete


def test_an_unusable_flag_leaves_the_night_untaped_with_a_reason_and_never_stops_it(
    tmp_path: Path, untaped_night: tuple[WeeklyWorkflowResult, dict[str, bytes]]
) -> None:
    untaped, _artifacts = untaped_night
    result, _output_dir = _fixture_night(tmp_path, {"record": "yes"})

    assert result.outcome == untaped.outcome
    assert _tape_problems(result) == [(STATUS_UNTAPED, REASON_CONFIG_INVALID)]
    assert not (tmp_path / "repository").exists()


# -- The config and Git ----------------------------------------------------------------


def _config_errors(run_tape: Any) -> list[str]:
    return [error for error in validate_config({"sources": [], "run_tape": run_tape}) if "run_tape" in error]


def test_the_config_accepts_the_switch_and_names_an_unusable_one() -> None:
    assert _config_errors({"record": True}) == []
    assert _config_errors({"record": False}) == []
    assert _config_errors({}) == []
    assert len(_config_errors({"record": "yes"})) == 1
    assert len(_config_errors({"recrod": True})) == 1
    assert len(_config_errors(True)) == 1


def test_the_tape_directory_is_ignored_by_git_so_the_workflow_never_commits_a_tape() -> None:
    # The envelope stages only what ``git status`` lists, which never lists an ignored path.
    tape_file = (TAPE_DIRECTORY / "2026-12-07_20261207T010000000000Z_first" / "manifest.json").as_posix()
    checked = subprocess.run(
        ["git", "-C", str(REPOSITORY), "check-ignore", "--no-index", "--quiet", tape_file],
        capture_output=True,
        check=False,
    )

    assert checked.returncode == 0

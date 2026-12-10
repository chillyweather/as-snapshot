"""Issue #1363: Night Replay of a taped night, with Tape Miss.

A small night is recorded once per test process: a Git repository holds the
state it starts from, the weekly workflow runs through its entry with fake
adapters whose model calls go through the real Codex CLI client to a fake
runner, the Run Tape records them, and a repository adapter commits the run
as the run server's state update. The tests then replay that night with the
command, in process, through the same workflow entry with every model call
answered from the tape.

The model client's replay is tested at its own seam on each backend, and the
refusal of the outside world through its context manager.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import socket
import subprocess
import threading
from collections.abc import Callable
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from autoscout import night_replay
from autoscout import taped_replay
from autoscout.git_envelope import GUARD_FILENAME
from autoscout.git_envelope import STATE_UPDATE_COMMIT_SUBJECT
from autoscout.model_client import ClaudeApiClient
from autoscout.model_client import CodexCliClient
from autoscout.model_client import ModelCallResult
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelFailure
from autoscout.model_client import ModelRequest
from autoscout.model_client import ModelUsage
from autoscout.model_client import OpenCodeCliClient
from autoscout.model_client import OpenCodeGoClient
from autoscout.model_client import PriorExchange
from autoscout.model_client import answering_model_calls
from autoscout.model_client import model_call_answer
from autoscout.model_client import model_call_question
from autoscout.night_replay import EXIT_DIFFERS
from autoscout.night_replay import EXIT_IDENTICAL
from autoscout.night_replay import EXIT_TAPE_MISS
from autoscout.night_replay import Verdict
from autoscout.night_replay import main
from autoscout.repository_root import REPOSITORY_ROOT_ENV
from autoscout.run_tape import MODEL_CALL
from autoscout.run_tape import TAPE_DIRECTORY
from autoscout.run_tape import list_taped_nights
from autoscout.run_tape import open_tape
from autoscout.run_tape import question_key
from autoscout.taped_replay import TapeAnswers
from autoscout.taped_replay import TapeMiss
from autoscout.taped_replay import compare_taped
from autoscout.taped_replay import refusing_outside_machine
from autoscout.weekly_workflow import WeeklyWorkflowAdapters
from autoscout.weekly_workflow import WorkflowOutcome
from autoscout.weekly_workflow import deterministic_adapters
from autoscout.weekly_workflow import run_weekly_workflow
from tests.built_once import built_once
from tests.built_once import without_background_git_maintenance
from tests.run_tape_support import needs_vcr
from tests.test_issue_1362_run_tape import SOURCES
from tests.test_issue_1362_run_tape import _answer_for
from tests.test_issue_1362_run_tape import _fixture_config
from tests.test_issue_1362_run_tape import _slug

REPOSITORY = Path(__file__).resolve().parents[1]
OWNER_POLICY = "configs/source-owner-policy.json"
RUN_DIR = "runs/night"
CONFIG = "configs/config.json"
NIGHT = date(2026, 7, 13)
COMMAND = ["--repository", "{repository}", "--run-dir", RUN_DIR, "--config", CONFIG]
PROMPT = "Extract the books of {name} from capture.json."

# Each call a replay let through to the fake model runner; a replay must leave it empty.
RUNNER_CALLS: list[list[str]] = []


def _git(repository: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repository, check=True, capture_output=True, text=True).stdout


def _fake_codex(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """The Codex process, replaced: it writes the answer its prompt asks for."""
    RUNNER_CALLS.append(command)
    response = Path(command[command.index("--output-last-message") + 1])
    response.write_text(json.dumps(_answer_for(command[-1])), encoding="utf-8")
    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")


class _Extraction:
    """Extraction through the real Codex CLI client, on bounded workers as in production."""

    def __init__(self, prompts: dict[str, str] | None = None) -> None:
        self._prompts = prompts or {}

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
        name = str(item["source_name"])
        work = output_dir.parent / "extraction-work" / _slug(name)
        work.mkdir(parents=True, exist_ok=True)
        (work / "capture.json").write_text(json.dumps(item["source_url"]), encoding="utf-8")
        request = ModelRequest(
            prompt=self._prompts.get(name, PROMPT).format(name=name),
            response_path=work / "response.json",
            model="a-model",
            reasoning_effort="high",
            working_dir=work,
            input_files=("capture.json",),
            purpose="extraction",
        )
        result = CodexCliClient().run(request, timeout=30, runner=_fake_codex)
        if result.status is not ModelCallStatus.ANSWERED:
            raise RuntimeError(f"extraction of {name} failed: {result.status}")
        artifact = {
            "source_name": name,
            "source_url": item["source_url"],
            "operation_id": item["operation_id"],
            "capture_sha256": item["capture_sha256"],
            "entries": json.loads((work / "response.json").read_text(encoding="utf-8"))["entries"],
        }
        (output_dir / str(item["expected_extraction_file"])).write_text(json.dumps(artifact), encoding="utf-8")


class _NightDate:
    def today(self) -> date:
        return NIGHT


def _stage_zero_probe(directory: Path) -> Callable[[], dict[str, Any]]:
    """The night's Stage 0 probe: one model call, as in production."""

    def probe() -> dict[str, Any]:
        directory.mkdir(parents=True, exist_ok=True)
        request = ModelRequest(prompt="Return OK", response_path=directory / "response.json", purpose="stage_zero")
        healthy = CodexCliClient().run(request, timeout=10, runner=_fake_codex).payload == {"ok": True}
        return {
            "status": "pass" if healthy else "fail",
            "reason_code": "codex_healthy" if healthy else "codex_exec_failed",
            "message": "Offline fixture probe.",
            "model": "a-model",
            "cli_version": "test",
            "detail": {},
        }

    return probe


def night_adapters(root: Path) -> WeeklyWorkflowAdapters:
    """The night's adapters over the checkout *root*: the replay builds them as the night did."""
    adapters = deterministic_adapters()
    adapters.codex = _Extraction()
    adapters.clock = _NightDate()
    adapters.stage_zero_codex_probe = _stage_zero_probe(root / "stage-zero")
    return adapters


def changed_prompt_adapters(root: Path) -> WeeklyWorkflowAdapters:
    """The night's adapters on code that asks the second source's extraction differently."""
    adapters = night_adapters(root)
    adapters.codex = _Extraction({SOURCES[1]: "List every book of {name} in capture.json."})
    return adapters


class _StateUpdate:
    """The run server's repository adapter, reduced to its commit: each finalization commits the run directory."""

    def __init__(self, repository: Path) -> None:
        self._repository = repository

    def preflight(self, validated_artifact_allowlist: set[Path] | None = None) -> dict[str, Any]:
        return {"status": "ok"}

    def update(self, validated_artifact_allowlist: set[Path] | None = None) -> dict[str, Any]:
        return {"status": "ok", "pulled": False}

    def finalize(self, output_dir: Path) -> dict[str, Any]:
        _git(self._repository, "add", "-A", RUN_DIR)
        if not _git(self._repository, "status", "--porcelain", "--", RUN_DIR).strip():
            return {"status": "noop"}
        _git(self._repository, "commit", "-q", "-m", STATE_UPDATE_COMMIT_SUBJECT)
        return {"status": "ok", "committed": True, "commit_hash": _git(self._repository, "rev-parse", "HEAD").strip()}

    def release_guard(self) -> None:
        pass


@contextlib.contextmanager
def _repository_root(repository: Path) -> Iterator[None]:
    saved = os.environ.get(REPOSITORY_ROOT_ENV)
    os.environ[REPOSITORY_ROOT_ENV] = str(repository)
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop(REPOSITORY_ROOT_ENV, None)
        else:
            os.environ[REPOSITORY_ROOT_ENV] = saved


def _record_the_night(directory: Path) -> None:
    repository = directory / "repository"
    (repository / "configs").mkdir(parents=True)
    _git(repository, "init", "-q", "-b", "main")
    without_background_git_maintenance(repository)
    _git(repository, "config", "user.name", "Taped Night")
    _git(repository, "config", "user.email", "taped-night@example.test")
    (repository / ".gitignore").write_text("data/\nruns/extraction-work/\n", encoding="utf-8")
    _fixture_config(repository / "configs", {"record": True})
    # The run server's checkout is both the code's repository root and the state's: the night reads its configs.
    shutil.copy(REPOSITORY / OWNER_POLICY, repository / OWNER_POLICY)
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "The state the night starts from")
    adapters = night_adapters(repository)
    adapters.repository = _StateUpdate(repository)
    adapters.run_tape_root = repository
    run_dir = repository / RUN_DIR
    with _repository_root(repository):
        result = run_weekly_workflow(repository / CONFIG, run_dir, run_dir, adapters=adapters)
    assert result.outcome is not WorkflowOutcome.INTERVENTION_REQUIRED, result.log[-3:]
    assert result.review_available


def _repository() -> Path:
    return built_once("issue-1363-taped-night", _record_the_night) / "repository"


def _command(*args: str) -> list[str]:
    return [*args, *(part.format(repository=_repository()) for part in COMMAND)]


@contextlib.contextmanager
def _watched_outside_calls(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Every connection and process the replay's workflow tries, refused or not."""
    attempts: list[str] = []
    refusing = taped_replay.refusing_outside_machine

    @contextlib.contextmanager
    def watched(answers: TapeAnswers) -> Iterator[None]:
        with refusing(answers):
            connect, popen = socket.socket.connect, subprocess.Popen

            def watched_connect(self: socket.socket, address: Any, *args: Any) -> Any:
                attempts.append(f"connection {address!r}")
                return connect(self, address, *args)

            class WatchedPopen(popen):  # type: ignore[valid-type,misc]
                def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
                    attempts.append(f"process {args!r}")
                    super().__init__(args, *rest, **kwargs)

            # Set and restored by hand: monkeypatch would restore the refusing versions after the test.
            socket.socket.connect = watched_connect  # type: ignore[method-assign]
            subprocess.Popen = WatchedPopen  # type: ignore[misc]
            try:
                yield
            finally:
                socket.socket.connect = connect  # type: ignore[method-assign]
                subprocess.Popen = popen  # type: ignore[misc]

    monkeypatch.setattr(taped_replay, "refusing_outside_machine", watched)
    yield attempts


def _night_tape() -> Path:
    (night,) = list_taped_nights(_repository() / TAPE_DIRECTORY)
    start = night.published_start
    assert start is not None
    return start.directory


# -- The recorded night ------------------------------------------------------------------


def test_the_replay_binds_the_stages_of_a_weekly_run_through_the_function_the_run_uses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from autoscout import weekly_workflow

    built = deterministic_adapters()
    bound: list[WeeklyWorkflowAdapters] = []
    monkeypatch.setattr(weekly_workflow, "weekly_adapters", lambda root, **kwargs: built)
    monkeypatch.setattr(weekly_workflow, "bind_weekly_stages", bound.append)
    assert taped_replay.production_replay_adapters(tmp_path) is built
    assert bound == [built]


@needs_vcr
def test_the_recorded_night_names_its_state_and_its_published_commit() -> None:
    repository = _repository()
    manifest = open_tape(_night_tape()).manifest
    commits = _git(repository, "log", "--format=%H", "--reverse").split()

    assert manifest["operation_date"] == NIGHT.isoformat()
    assert manifest["state_commit"] == commits[0]
    assert manifest["published"] is True
    assert manifest["published_commit"] == commits[-1]
    assert manifest["outcome"].startswith("completed/")


# -- Replaying it ------------------------------------------------------------------------


@needs_vcr
def test_the_command_replays_a_taped_night_through_the_workflow_and_finds_it_identical(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = _repository()  # records the night first, if this process has not yet
    head = _git(repository, "rev-parse", "HEAD")
    RUNNER_CALLS.clear()

    with _watched_outside_calls(monkeypatch) as attempts:
        code = main(_command(NIGHT.isoformat()), replay_adapters=night_adapters)

    out = capsys.readouterr().out
    assert code == EXIT_IDENTICAL, out
    assert f": {Verdict.IDENTICAL.value} " in out
    assert _night_tape().name in out
    # Every model call was answered from the tape: none reached the runner, nothing left the process.
    assert RUNNER_CALLS == []
    assert attempts == []
    # No commit, no push, no lock: the repository is as the night left it.
    assert _git(repository, "rev-parse", "HEAD") == head
    assert _git(repository, "status", "--porcelain", "--untracked-files=no") == ""
    assert not (repository / GUARD_FILENAME).exists()
    assert not (repository / RUN_DIR / GUARD_FILENAME).exists()


@needs_vcr
def test_the_replay_believes_it_is_the_night_s_date(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(_command(NIGHT.isoformat(), "--keep-workdir"), replay_adapters=night_adapters)

    out = capsys.readouterr().out
    assert code == EXIT_IDENTICAL, out
    workdir = Path(next(line for line in out.splitlines() if line.startswith("Replay directory kept")).split(": ")[1])
    try:
        run_dir = workdir / "checkout" / RUN_DIR
        review = (run_dir / "weekly-review.html").read_text(encoding="utf-8")
        assert NIGHT.isoformat() in review
        assert date.today().isoformat() not in review
        candidates = json.loads((run_dir / "scouting-candidates.json").read_text(encoding="utf-8"))
        assert {
            evidence["source_check_date"] for candidate in candidates for evidence in candidate["source_evidence"]
        } == {NIGHT.isoformat()}
    finally:
        subprocess.run(["rm", "-rf", str(workdir)], check=True)


@needs_vcr
def test_a_replay_on_another_date_differs(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    replaying = taped_replay.replaying

    def on_another_date(adapters: WeeklyWorkflowAdapters, answers: TapeAnswers, run_date: date) -> Any:
        return replaying(adapters, answers, date(2026, 7, 20))

    monkeypatch.setattr(taped_replay, "replaying", on_another_date)
    code = main(_command(NIGHT.isoformat()), replay_adapters=night_adapters)

    out = capsys.readouterr().out
    assert code == EXIT_DIFFERS, out
    assert "scouting-candidates.json" in out


@needs_vcr
def test_a_changed_model_request_ends_the_replay_as_a_tape_miss_naming_the_stage_and_the_question(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    command = _command(NIGHT.isoformat())  # records the night first, if this process has not yet
    RUNNER_CALLS.clear()

    with _watched_outside_calls(monkeypatch) as attempts:
        code = main(command, replay_adapters=changed_prompt_adapters)

    out = capsys.readouterr().out
    assert code == EXIT_TAPE_MISS, out
    (line,) = [line for line in out.splitlines() if f": {Verdict.TAPE_MISS.value}: " in line]
    assert "at stage codex:" in line
    assert f"List every book of {SOURCES[1]}" in line
    assert "extraction model call" in line
    assert RUNNER_CALLS == []
    assert attempts == []


@needs_vcr
def test_the_first_half_can_still_be_replayed_from_git(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(_command(NIGHT.isoformat(), "--first-half"))

    out = capsys.readouterr().out
    assert _night_tape().name not in out
    assert code == EXIT_IDENTICAL, out


def _taping_night_adapters(root: Path) -> WeeklyWorkflowAdapters:
    """The night's adapters with the tape root the production factory sets on its checkout (#1371)."""
    adapters = night_adapters(root)
    adapters.run_tape_root = root
    return adapters


def _files_under(directory: Path) -> set[Path]:
    return {path.relative_to(directory) for path in directory.rglob("*")} if directory.exists() else set()


@needs_vcr
@pytest.mark.parametrize("how", [[], ["--first-half"]], ids=["whole night", "first half from Git"])
def test_a_replay_records_no_tape_although_the_night_s_config_asks_for_one(
    how: list[str], capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from autoscout import weekly_workflow

    repository = _repository()  # the night's config says "run_tape": {"record": true}
    tapes_before = _files_under(repository / TAPE_DIRECTORY)
    started: list[Path] = []

    class WatchedRecorder(weekly_workflow.RunTapeRecorder):  # type: ignore[misc,name-defined]
        """A recorder writes nothing until a call reaches it, but a started one already wraps the model client and the network."""

        def __init__(self, directory: Path, *args: Any, **kwargs: Any) -> None:
            started.append(directory)
            super().__init__(directory, *args, **kwargs)

    monkeypatch.setattr(weekly_workflow, "RunTapeRecorder", WatchedRecorder)

    code = main(_command(NIGHT.isoformat(), *how, "--keep-workdir"), replay_adapters=_taping_night_adapters)

    out = capsys.readouterr().out
    assert code == EXIT_IDENTICAL, out
    workdir = Path(next(line for line in out.splitlines() if line.startswith("Replay directory kept")).split(": ")[1])
    try:
        assert started == [], "the replay started a Run Tape recorder"
        assert not list(workdir.rglob(TAPE_DIRECTORY.as_posix())), (
            "the replay wrote a Run Tape into its private checkout"
        )
        assert _files_under(repository / TAPE_DIRECTORY) == tapes_before
    finally:
        subprocess.run(["rm", "-rf", str(workdir)], check=True)


@needs_vcr
def test_the_listing_names_the_taped_night_beside_the_night_in_git(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(_command("--list"))

    out = capsys.readouterr().out
    assert code == EXIT_IDENTICAL
    (line,) = [line for line in out.splitlines() if line.startswith(NIGHT.isoformat())]
    assert "first half: complete" in line
    assert f"from Run Tape {_night_tape().name}" in line
    assert "first start" in line
    assert "model calls" in line
    assert "Taped nights: 1; whole night replayable 1" in out


@needs_vcr
def test_a_night_whose_published_start_has_no_complete_tape_gets_the_first_half_from_git(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = tmp_path / "repository"
    subprocess.run(["cp", "-a", str(_repository()), str(repository)], check=True)
    (tape,) = (repository / TAPE_DIRECTORY).iterdir()
    manifest = json.loads((tape / "manifest.json").read_text(encoding="utf-8"))
    (tape / "manifest.json").write_text(json.dumps({**manifest, "complete": False}), encoding="utf-8")
    command = [NIGHT.isoformat(), "--repository", str(repository), "--run-dir", RUN_DIR, "--config", CONFIG]

    assert main(["--list", *command[1:]]) == EXIT_IDENTICAL
    listing = capsys.readouterr().out
    assert f"whole night: {Verdict.NOT_REPLAYABLE.value}: the Run Tape {tape.name} of the published start" in listing

    code = main(command)
    out = capsys.readouterr().out
    assert code == EXIT_IDENTICAL, out
    assert tape.name not in out


# -- The outside world -------------------------------------------------------------------


def _answers() -> TapeAnswers:
    return TapeAnswers(open_tape(_night_tape()))


@needs_vcr
def test_the_replay_refuses_every_connection_that_is_not_to_the_local_machine() -> None:
    answers = _answers()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        with refusing_outside_machine(answers):
            with socket.create_connection(("127.0.0.1", port), timeout=5):
                pass
            with socket.create_connection(("localhost", port), timeout=5):
                pass
            with pytest.raises(TapeMiss), socket.socket(socket.AF_INET, socket.SOCK_STREAM) as outside:
                outside.connect(("192.0.2.1", 80))
            with pytest.raises(TapeMiss):
                socket.create_connection(("example.com", 443), timeout=5)
            with pytest.raises(TapeMiss):
                socket.getaddrinfo("example.com", 443)
            with pytest.raises(TapeMiss):
                subprocess.run(["true"], check=False)

    miss = answers.first_miss
    assert miss is not None
    assert "192.0.2.1:80" in miss.question
    # Outside the replay, nothing is refused.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        socket.create_connection(server.getsockname(), timeout=5).close()


# -- The model client, at its seam -------------------------------------------------------


class _OneAnswer:
    """A responder holding one recorded answer for one question."""

    def __init__(self, question: dict[str, Any], answer: dict[str, Any]) -> None:
        self._key = question_key(MODEL_CALL, question)
        self._answer = answer
        self.asked: list[str] = []

    def answer_model_call(self, question: dict[str, Any], *, purpose: str) -> dict[str, Any]:
        self.asked.append(purpose)
        if question_key(MODEL_CALL, question) != self._key:
            raise TapeMiss(taped_replay.Miss("test", question["prompt"]))
        return self._answer


def _request(directory: Path, prompt: str = "Describe the books.") -> ModelRequest:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "items.json").write_text("[]", encoding="utf-8")
    return ModelRequest(
        prompt=prompt,
        response_path=directory / "response.json",
        model="a-model",
        reasoning_effort="high",
        working_dir=directory,
        input_files=("items.json",),
        purpose="description",
    )


def _no_outside_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a replayed model call reached outside the process")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    monkeypatch.setattr(subprocess, "Popen", refused)


@pytest.mark.parametrize(
    "client",
    [CodexCliClient(), ClaudeApiClient(), OpenCodeGoClient(), OpenCodeCliClient()],
    ids=lambda client: client.backend,
)
def test_a_replayed_call_returns_the_recorded_answer_on_each_backend_and_a_changed_one_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: Any
) -> None:
    request = _request(tmp_path / "night")
    recorded = ModelCallResult(
        ModelCallStatus.ANSWERED, 0, payload={"book": "A Book"}, usage=ModelUsage(input=10, output=3)
    )
    responder = _OneAnswer(
        model_call_question(client.backend, request), model_call_answer(recorded, b'{"book": "A Book"}')
    )
    replayed_request = _request(tmp_path / "replay")
    _no_outside_calls(monkeypatch)

    with answering_model_calls(responder):
        result = client.run(replayed_request, timeout=5)
        with pytest.raises(TapeMiss):
            client.run(_request(tmp_path / "changed", "Describe the books briefly."), timeout=5)

    assert result == recorded
    assert json.loads(replayed_request.response_path.read_text(encoding="utf-8")) == {"book": "A Book"}
    assert not (tmp_path / "changed" / "response.json").exists()
    assert responder.asked == ["description", "description"]


def test_a_replayed_failure_comes_back_as_the_same_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    request = _request(tmp_path / "night")
    failures = [
        ModelCallResult(ModelCallStatus.EXIT_NONZERO, 1, stderr="usage limit", failure=ModelFailure.USAGE_LIMIT),
        ModelCallResult(ModelCallStatus.TIMEOUT),
        ModelCallResult(ModelCallStatus.NOT_STARTED, spawn_error=FileNotFoundError(2, "No such file", "codex")),
    ]
    _no_outside_calls(monkeypatch)
    for recorded in failures:
        responder = _OneAnswer(model_call_question("codex-cli", request), model_call_answer(recorded, None))
        with answering_model_calls(responder):
            result = CodexCliClient().run(_request(tmp_path / "replay"), timeout=5)
        assert (result.status, result.returncode, result.stderr, result.failure) == (
            recorded.status,
            recorded.returncode,
            recorded.stderr,
            recorded.failure,
        )
        assert type(result.spawn_error) is type(recorded.spawn_error)
        assert not (tmp_path / "replay" / "response.json").exists()


def test_the_supervised_extraction_call_is_answered_from_the_tape_and_its_timeout_replayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from autoscout.codex_recovery import CodexCliExtractionAgent

    agent = CodexCliExtractionAgent.__new__(CodexCliExtractionAgent)
    # The replay leaves on the agent's telemetry what the night's supervision observed (#1365).
    agent._telemetry = threading.local()

    def supervised(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a replayed extraction started Codex")

    monkeypatch.setattr(agent, "_run_codex", supervised, raising=False)
    request = _request(tmp_path / "night")
    question = model_call_question("codex-cli", request)
    answered = model_call_answer(
        ModelCallResult(ModelCallStatus.ANSWERED, 0, payload={"entries": []}), b'{"entries": []}'
    )
    replay = _request(tmp_path / "replay")

    with answering_model_calls(_OneAnswer(question, answered)):
        assert agent._run_taped_codex(CodexCliClient(), replay, tmp_path, replay.response_path, 5) == (0, "")
    assert json.loads(replay.response_path.read_text(encoding="utf-8")) == {"entries": []}

    with answering_model_calls(_OneAnswer(question, model_call_answer(ModelCallResult(ModelCallStatus.TIMEOUT), None))):
        with pytest.raises(subprocess.TimeoutExpired):
            agent._run_taped_codex(CodexCliClient(), replay, tmp_path, replay.response_path, 5)


def test_a_follow_up_is_found_although_the_call_it_follows_ran_in_another_directory(tmp_path: Path) -> None:
    def follow_up(directory: Path) -> dict[str, Any]:
        first = _request(directory / "first")
        return model_call_question(
            "claude-api",
            ModelRequest(
                prompt="Try again.",
                response_path=directory / "followup.json",
                follows=PriorExchange(first, '{"entries": []}'),
                purpose="extraction_followup",
            ),
        )

    assert question_key(MODEL_CALL, follow_up(tmp_path / "night")) == question_key(
        MODEL_CALL, follow_up(tmp_path / "replay")
    )


# -- The comparison ----------------------------------------------------------------------


def test_a_declared_volatile_field_is_left_out_of_the_comparison(tmp_path: Path) -> None:
    for side, title in (("night", "A Book"), ("replay", "A Book, Revised")):
        directory = tmp_path / side
        directory.mkdir()
        for name in taped_replay.TAPED_ARTIFACTS:
            records = [{"identity_key": "a-book", "title": title}] if name != "weekly-review.html" else None
            content = json.dumps(records) if records is not None else "<html></html>"
            (directory / name).write_text(content, encoding="utf-8")

    differing = compare_taped(tmp_path / "night", tmp_path / "replay", volatile=())
    assert [difference.partition(":")[0] for difference in differing] == [
        "scouting-candidates.json",
        "source-mentions.json",
        "candidate-history.json",
    ]
    assert compare_taped(tmp_path / "night", tmp_path / "replay", volatile=("title", "history.title")) == ()


def test_a_tape_miss_has_its_own_exit_code() -> None:
    assert night_replay.VERDICT_EXIT_CODES[Verdict.TAPE_MISS] == EXIT_TAPE_MISS

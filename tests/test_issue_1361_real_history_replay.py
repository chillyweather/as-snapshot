"""The real history's nights that today's code cannot read (#1361).

Nights up to 2026-09-03 were captured before every source had to declare a
language (#645). Their worklists carry source metadata without one, and the
current code has no reading for that, so such a night is ``not replayable``
with that reason, decided from the night's own worklist. A replay that fails
the same way on a night whose sources do declare a language stays an error,
so a change that breaks the reading of a good night is never passed off as
missing evidence.

The repository holds the two nights of #1359's fixture and a third night
whose worklist has one source without a language, built once per process.
"""

from __future__ import annotations

import contextlib
import io
import json
import socket
from pathlib import Path
from typing import Any

import pytest

import autoscout.night_replay as night_replay
import autoscout.pipeline as pipeline
import autoscout.source_language as source_language
from autoscout.git_envelope import STATE_UPDATE_COMMIT_SUBJECT
from autoscout.night_replay import EXIT_IDENTICAL
from autoscout.night_replay import EXIT_NOT_REPLAYABLE
from autoscout.night_replay import EXIT_REFUSED
from autoscout.night_replay import Evidence
from autoscout.night_replay import assess_evidence
from autoscout.night_replay import main
from tests.built_once import built_once
from tests.test_issue_1359_history_replay import FIRST_NIGHT
from tests.test_issue_1359_history_replay import RUN_DIR
from tests.test_issue_1359_history_replay import SECOND_NIGHT
from tests.test_issue_1359_history_replay import _build_two_nights
from tests.test_issue_1359_history_replay import _commit_all
from tests.test_issue_1359_history_replay import _write_json

EARLY_NIGHT = "2026-11-06"
UNDECLARED_SOURCE = "Fixture Ranking B"
NO_LANGUAGE_REASON = (
    "sources of the night's worklist declare no language, which the current code requires (#645): Fixture Ranking B"
)


def _early_night(repo: Path, run_date: str) -> None:
    """A state update whose worklist was captured before sources declared a language."""
    run_dir = repo / RUN_DIR
    worklist = json.loads((run_dir / "codex-extraction-worklist.json").read_text(encoding="utf-8"))
    items = []
    for item in worklist["work_items"]:
        if item["source_name"] == UNDECLARED_SOURCE:
            metadata = {key: value for key, value in item["source_metadata"].items() if key != "language"}
            item = {**item, "source_metadata": metadata}
        items.append(item)
    _write_json(
        run_dir / "codex-extraction-worklist.json",
        {**worklist, "run_date": run_date, "operation_id": f"operation-{run_date}", "work_items": items},
    )
    summary = json.loads((run_dir / "run-summary.json").read_text(encoding="utf-8"))
    _write_json(run_dir / "run-summary.json", {**summary, "run_date": run_date})
    _commit_all(repo, STATE_UPDATE_COMMIT_SUBJECT)


def _build(directory: Path) -> None:
    # Finalization prints its counts; they are not the output of a test's command.
    with contextlib.redirect_stdout(io.StringIO()):
        _build_two_nights(directory)
    _early_night(directory / "repo", EARLY_NIGHT)


def _main(*args: str) -> int:
    repository = built_once("issue-1361-early-night", _build) / "repo"
    return main([*args, "--run-dir", RUN_DIR, "--repository", str(repository)])


@pytest.fixture(autouse=True)
def connections(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Refuse and record every connection the test process tries to open."""
    attempts: list[Any] = []

    def refuse(self: socket.socket, address: Any, *args: Any) -> None:
        attempts.append(address)
        raise OSError("the test refuses every connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    return attempts


def _item(name: str, metadata: Any) -> dict[str, Any]:
    slug = name.lower()
    return {
        "source_name": name,
        "capture_file": f"codex-capture-{slug}.json",
        "expected_extraction_file": f"{slug}-codex-extraction.json",
        "source_metadata": metadata,
    }


def _assess(*items: dict[str, Any]) -> Evidence:
    names = frozenset(name for item in items for name in (item["capture_file"], item["expected_extraction_file"]))
    return assess_evidence(
        config="configs/weekly.json",
        config_present=True,
        worklist={"work_items": list(items)},
        outcomes=None,
        names=names,
    )


def test_a_worklist_source_without_a_language_makes_the_night_not_replayable() -> None:
    assert _assess(_item("A", {"language": "English"}), _item("B", {"language": "es"})) == Evidence()

    for metadata in ({}, {"language": ""}, {"language": "  "}, None):
        evidence = _assess(_item("A", {"language": "English"}), _item("B", metadata), _item("C", {"country": "US"}))
        assert evidence.reason.startswith("sources of the night's worklist declare no language")
        assert evidence.reason.endswith(": B, C")
        assert evidence.missing_sources == ()


def test_a_night_captured_before_sources_declared_a_language_is_not_replayable_not_an_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _main("..", "--jobs", "1") == EXIT_NOT_REPLAYABLE

    lines = capsys.readouterr().out.splitlines()
    assert ": identical (" in lines[0]
    assert ": identical (" in lines[1]
    assert lines[2].startswith(f"Night {EARLY_NIGHT} (commit ")
    assert f": not replayable: {NO_LANGUAGE_REASON}" in lines[2]
    assert lines[3] == "Nights: 3; 2 identical, 0 differs, 1 not replayable, 0 error; 0 with sources not replayable"

    assert _main(EARLY_NIGHT, "--list") == EXIT_IDENTICAL
    assert f"  not replayable: {NO_LANGUAGE_REASON}" in capsys.readouterr().out


def test_the_same_failure_on_a_night_whose_sources_declare_a_language_stays_an_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_pipeline = pipeline.run_pipeline

    def failing_like_an_undeclared_language(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("effective_date") == SECOND_NIGHT:
            raise ValueError(f"source {UNDECLARED_SOURCE!r} declares no language: cannot decide the helper contract")
        return run_pipeline(*args, **kwargs)

    monkeypatch.setattr(pipeline, "run_pipeline", failing_like_an_undeclared_language)

    assert _main(f"{FIRST_NIGHT}..{SECOND_NIGHT}", "--jobs", "1") == EXIT_REFUSED

    lines = capsys.readouterr().out.splitlines()
    assert ": identical (" in lines[0]
    assert ": error: the replay stopped with ValueError: source 'Fixture Ranking B' declares no language" in lines[1]
    assert lines[2] == "Nights: 2; 1 identical, 0 differs, 0 not replayable, 1 error; 0 with sources not replayable"


def test_the_rule_reads_the_night_and_never_asks_the_current_code(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_reading(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the evidence survey must not ask the current code whether it reads the night")

    monkeypatch.setattr(night_replay, "materialize_from_git", no_reading)
    monkeypatch.setattr(night_replay, "replay_first_half", no_reading)
    monkeypatch.setattr(source_language, "requires_english_helper_fields", no_reading)

    assert _main(EARLY_NIGHT) == EXIT_NOT_REPLAYABLE

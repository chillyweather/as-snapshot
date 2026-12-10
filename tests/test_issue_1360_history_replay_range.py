"""Night Replay of a range of past nights, the listing and "not replayable" (#1360).

The repository holds the two nights of #1359's fixture and two more, built
once per test process:

- a third night started twice (a restart); its second start committed no
  extraction artifact of Fixture Ranking B, as if the file had been kept out
  of Git, so that source's part of the night is not replayable;
- a fourth night whose extraction outcomes are unfinished, so its
  finalization cannot run and the whole night is not replayable.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import socket
from pathlib import Path
from typing import Any

import pytest

import autoscout.night_replay as night_replay
import autoscout.pipeline as pipeline
from autoscout.git_envelope import STATE_UPDATE_COMMIT_SUBJECT
from autoscout.night_replay import EXIT_DIFFERS
from autoscout.night_replay import EXIT_IDENTICAL
from autoscout.night_replay import EXIT_NOT_REPLAYABLE
from autoscout.night_replay import EXIT_REFUSED
from autoscout.night_replay import EXIT_TAPE_MISS
from autoscout.night_replay import Evidence
from autoscout.night_replay import assess_evidence
from autoscout.night_replay import main
from autoscout.night_replay import range_exit_code
from tests.built_once import built_once
from tests.test_issue_1359_history_replay import FIRST_NIGHT
from tests.test_issue_1359_history_replay import RUN_DIR
from tests.test_issue_1359_history_replay import SECOND_NIGHT
from tests.test_issue_1359_history_replay import SHARED_AUTHOR
from tests.test_issue_1359_history_replay import SHARED_BOOK
from tests.test_issue_1359_history_replay import _build_two_nights
from tests.test_issue_1359_history_replay import _commit_all
from tests.test_issue_1359_history_replay import _entry
from tests.test_issue_1359_history_replay import _night
from tests.test_issue_1359_history_replay import _write_json

THIRD_NIGHT = "2026-11-04"
FOURTH_NIGHT = "2026-11-05"
LEFT_OUT_SOURCE = "Fixture Ranking B"
LEFT_OUT_ARTIFACT = "ranking-b-codex-extraction.json"
RANKING_ONLY_BOOK = "Night Ferry"
LIST_ONLY_BOOK = "Lone Lantern"


def _lose_the_ranking_artifact(run_dir: Path, store: Any) -> None:
    """The night had the artifact; Git does not get it."""
    (run_dir / LEFT_OUT_ARTIFACT).unlink()


def _unfinished_night(repo: Path, run_date: str) -> None:
    """A state update whose extraction round did not end: finalization cannot run on it."""
    run_dir = repo / RUN_DIR
    worklist = json.loads((run_dir / "codex-extraction-worklist.json").read_text(encoding="utf-8"))
    _write_json(
        run_dir / "codex-extraction-worklist.json",
        {**worklist, "run_date": run_date, "operation_id": f"operation-{run_date}"},
    )
    _write_json(
        run_dir / "codex-extraction-outcomes.json",
        {"outcomes": [{"source_name": "Fixture List A", "outcome": "absent", "terminal_class": "unfinished"}]},
    )
    summary = json.loads((run_dir / "run-summary.json").read_text(encoding="utf-8"))
    _write_json(run_dir / "run-summary.json", {**summary, "run_date": run_date})
    _commit_all(repo, STATE_UPDATE_COMMIT_SUBJECT)


def _build_four_nights(directory: Path) -> None:
    _build_two_nights(directory)
    repo = directory / "repo"
    sources = [
        (
            "list-a",
            "Fixture List A",
            "media/curated list",
            [
                _entry(SHARED_BOOK, SHARED_AUTHOR, "https://example.test/list-a", "media/curated list"),
                _entry(LIST_ONLY_BOOK, "Bo Baker", "https://example.test/list-a", "media/curated list"),
            ],
        ),
        (
            "ranking-b",
            LEFT_OUT_SOURCE,
            "bestseller/ranking",
            [
                _entry(
                    f"{SHARED_BOOK}: Money and Memory",
                    SHARED_AUTHOR,
                    "https://example.test/ranking-b",
                    "bestseller/ranking",
                ),
                _entry(RANKING_ONLY_BOOK, "Fay Fenwick", "https://example.test/ranking-b", "bestseller/ranking"),
            ],
        ),
    ]
    # A first start that captured one source, then a restart that captured both.
    _night(repo, THIRD_NIGHT, sources[:1])
    _night(repo, THIRD_NIGHT, sources, later_stages=_lose_the_ranking_artifact)
    _unfinished_night(repo, FOURTH_NIGHT)


def _quietly_build_four_nights(directory: Path) -> None:
    # Finalization prints its counts; they are not the output of a test's command.
    with contextlib.redirect_stdout(io.StringIO()):
        _build_four_nights(directory)


def _repository() -> Path:
    return built_once("issue-1360-four-nights", _quietly_build_four_nights) / "repo"


def _main(*args: str) -> int:
    return main([*args, "--run-dir", RUN_DIR, "--repository", str(_repository())])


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


def _no_replay(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("the listing must not replay a night")


def test_the_listing_names_each_night_and_how_completely_it_replays(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(night_replay, "materialize_from_git", _no_replay)
    monkeypatch.setattr(night_replay, "replay_first_half", _no_replay)

    assert _main("--list") == EXIT_IDENTICAL

    lines = capsys.readouterr().out.splitlines()
    assert [line.split("  ")[0] for line in lines[:4]] == [FIRST_NIGHT, SECOND_NIGHT, THIRD_NIGHT, FOURTH_NIGHT]
    assert lines[0].endswith("  first half: complete")
    assert lines[1].endswith("  first half: complete")
    assert lines[2].endswith(
        f"  first half: partial (not replayable: {LEFT_OUT_SOURCE})  (2 starts in Git; the last is replayed)"
    )
    assert "  not replayable: the night's extraction outcomes are unfinished for Fixture List A" in lines[3]
    assert lines[4] == "Nights in Git: 4; first half complete 2, partial 1, not replayable 1"
    assert len(lines) == 5


def test_the_listing_of_a_range_and_of_a_date_git_does_not_hold(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(night_replay, "materialize_from_git", _no_replay)

    assert _main(f"{SECOND_NIGHT}..{THIRD_NIGHT}", "--list") == EXIT_IDENTICAL
    assert [line.split("  ")[0] for line in capsys.readouterr().out.splitlines()] == [
        SECOND_NIGHT,
        THIRD_NIGHT,
        "Nights in Git: 2; first half complete 1, partial 1, not replayable 0",
    ]

    assert _main("2026-11-09", "--list") == EXIT_IDENTICAL
    assert capsys.readouterr().out.startswith("2026-11-09  not replayable: Git holds no night of 2026-11-09")


def test_a_range_prints_one_verdict_per_night_in_date_order(capsys: pytest.CaptureFixture[str]) -> None:
    assert _main("..", "--jobs", "1") == EXIT_NOT_REPLAYABLE

    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 5
    assert lines[0].startswith(f"Night {FIRST_NIGHT} (commit ")
    assert re.search(r": identical \(\d+ books compared\)$", lines[0])
    assert lines[1].startswith(f"Night {SECOND_NIGHT} (commit ")
    assert ": identical (" in lines[1]
    assert lines[2].startswith(f"Night {THIRD_NIGHT} (commit ")
    assert ", the last of 2 starts): identical (" in lines[2]
    assert lines[2].endswith(f"; not replayable: {LEFT_OUT_SOURCE}")
    assert lines[3].startswith(f"Night {FOURTH_NIGHT} (commit ")
    assert ": not replayable: the night's extraction outcomes are unfinished for Fixture List A" in lines[3]
    assert lines[4] == ("Nights: 4; 3 identical, 0 differs, 1 not replayable, 0 error; 1 with sources not replayable")


def test_a_range_comes_out_the_same_with_one_job_and_with_several(capsys: pytest.CaptureFixture[str]) -> None:
    assert _main("..", "--jobs", "1") == EXIT_NOT_REPLAYABLE
    serial = capsys.readouterr().out

    assert _main("..", "--jobs", "3") == EXIT_NOT_REPLAYABLE
    parallel = capsys.readouterr()

    assert parallel.out == serial
    # A progress line for each night that ran; the night without evidence ran nowhere.
    assert sorted(line.split()[1] for line in parallel.err.splitlines()) == [
        FIRST_NIGHT,
        SECOND_NIGHT,
        THIRD_NIGHT,
    ]


def test_a_night_without_its_evidence_is_not_replayable_not_differs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(night_replay, "materialize_from_git", _no_replay)

    assert _main(FOURTH_NIGHT) == EXIT_NOT_REPLAYABLE

    out = capsys.readouterr().out
    assert out.startswith(f"Night {FOURTH_NIGHT} (commit ")
    assert ": not replayable: the night's extraction outcomes are unfinished for Fixture List A" in out
    assert "differs" not in out


def _plant_another_signal_count(monkeypatch: pytest.MonkeyPatch) -> None:
    build = pipeline.build_scouting_candidates

    def build_with_another_count(*args: Any, **kwargs: Any) -> Any:
        candidates, exclusions = build(*args, **kwargs)
        for candidate in candidates:
            candidate.data["independent_signal_count"] = 7
        return candidates, exclusions

    monkeypatch.setattr(pipeline, "build_scouting_candidates", build_with_another_count)


def test_a_source_not_in_git_is_named_and_the_rest_of_the_night_is_compared(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _main(THIRD_NIGHT) == EXIT_IDENTICAL
    out = capsys.readouterr().out
    assert re.search(rf": identical \(\d+ books compared\); not replayable: {LEFT_OUT_SOURCE}\n$", out)

    _plant_another_signal_count(monkeypatch)
    assert _main(THIRD_NIGHT) == EXIT_DIFFERS

    out = capsys.readouterr().out
    assert out.splitlines()[0].endswith(f"; not replayable: {LEFT_OUT_SOURCE}")
    assert f"- {LIST_ONLY_BOOK} by Bo Baker" in out
    assert "    independent_signal_count: night 1; replay 7" in out
    # The book only the left-out source saw is not compared, though the replay never built it.
    assert RANKING_ONLY_BOOK not in out


def test_a_night_whose_replay_fails_is_an_error_and_the_others_still_get_verdicts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_pipeline = pipeline.run_pipeline

    def failing_on_the_second_night(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("effective_date") == SECOND_NIGHT:
            raise RuntimeError("planted failure")
        return run_pipeline(*args, **kwargs)

    monkeypatch.setattr(pipeline, "run_pipeline", failing_on_the_second_night)

    assert _main(f"..{THIRD_NIGHT}", "--jobs", "1") == EXIT_REFUSED

    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert ": identical (" in lines[0]
    assert lines[1].startswith(f"Night {SECOND_NIGHT} (commit ")
    assert ": error: the replay stopped with RuntimeError: planted failure" in lines[1]
    assert ": identical (" in lines[2]
    assert lines[3] == "Nights: 3; 2 identical, 0 differs, 0 not replayable, 1 error; 1 with sources not replayable"
    assert "Traceback" in captured.err


def test_differences_of_a_range_and_the_summary_only_output(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _plant_another_signal_count(monkeypatch)

    # A night that differs outranks a night that is not replayable.
    assert _main(f"{SECOND_NIGHT}..", "--jobs", "1") == EXIT_DIFFERS
    full = capsys.readouterr().out.splitlines()

    assert _main(f"{SECOND_NIGHT}..", "--jobs", "1", "--summary") == EXIT_DIFFERS
    summary = capsys.readouterr().out.splitlines()

    assert summary == [*full[:3], full[-1]]
    assert ": differs (" in summary[0]
    assert ": differs (" in summary[1]
    assert summary[-1].startswith("Nights: 3; 0 identical, 2 differs, 1 not replayable, 0 error")
    details = full[3:-1]
    assert details[1] == f"{summary[0].split(': differs')[0]}: differs"
    assert "    independent_signal_count: night 1; replay 7" in details


@pytest.mark.parametrize(
    ("codes", "expected"),
    [
        ([EXIT_IDENTICAL, EXIT_IDENTICAL], EXIT_IDENTICAL),
        ([EXIT_IDENTICAL, EXIT_NOT_REPLAYABLE], EXIT_NOT_REPLAYABLE),
        ([EXIT_NOT_REPLAYABLE, EXIT_TAPE_MISS], EXIT_TAPE_MISS),
        ([EXIT_TAPE_MISS, EXIT_DIFFERS, EXIT_NOT_REPLAYABLE], EXIT_DIFFERS),
        ([EXIT_DIFFERS, EXIT_REFUSED, EXIT_IDENTICAL], EXIT_REFUSED),
    ],
)
def test_the_exit_code_of_a_mixed_range_follows_the_precedence(codes: list[int], expected: int) -> None:
    assert range_exit_code(codes) == expected


def test_an_empty_range_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert _main("2027-01-01..") == EXIT_REFUSED

    assert "Git holds no night" in capsys.readouterr().err


def test_a_range_that_ends_before_it_starts_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main([f"{SECOND_NIGHT}..{FIRST_NIGHT}"])

    assert stopped.value.code == EXIT_REFUSED


def test_no_night_and_no_listing_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main([])

    assert stopped.value.code == EXIT_REFUSED


def test_help_is_printed_in_process_with_every_option(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--help"])

    assert stopped.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: replay-night")
    for option in ("--list", "--summary", "--jobs", "--run-dir", "--config", "--repository", "--keep-workdir"):
        assert option in out


NAMES = frozenset({"codex-capture-a.json", "a-codex-extraction.json", "codex-capture-b.json", "precollected-c.json"})
ITEMS = [
    {
        "source_name": "A",
        "capture_file": "codex-capture-a.json",
        "expected_extraction_file": "a-codex-extraction.json",
        "source_metadata": {"language": "English"},
    },
    {
        "source_name": "B",
        "capture_file": "codex-capture-b.json",
        "expected_extraction_file": "b-codex-extraction.json",
        "source_metadata": {"language": "English"},
    },
]


def _assess(**overrides: Any) -> Evidence:
    arguments: dict[str, Any] = {
        "config": "configs/weekly.json",
        "config_present": True,
        "worklist": {
            "work_items": ITEMS,
            "precollected_sources": [{"name": "C", "recorded_mentions_file": "precollected-c.json"}],
        },
        "outcomes": None,
        "names": NAMES,
    }
    return assess_evidence(**{**arguments, **overrides})


def test_the_evidence_of_a_night_decides_what_is_replayable() -> None:
    # B's artifact is not in the tree and no outcome says the night lacked it.
    assert _assess() == Evidence(missing_sources=("B",))
    # The night's own outcome says it had no artifact of B: its absence is the night's result.
    for outcome in ("rejected", "absent"):
        assert _assess(outcomes={"outcomes": [{"source_name": "B", "outcome": outcome}]}) == Evidence()
    assert _assess(outcomes={"outcomes": [{"source_name": "B", "outcome": "artifact_present"}]}) == Evidence(
        missing_sources=("B",)
    )
    # A capture or a pre-collected result that is not in the tree.
    assert _assess(names=NAMES - {"codex-capture-a.json"} | {"b-codex-extraction.json"}) == Evidence(
        missing_sources=("A",)
    )
    assert _assess(names=NAMES - {"precollected-c.json"} | {"b-codex-extraction.json"}) == Evidence(
        missing_sources=("C",)
    )


def test_a_night_finalization_cannot_run_on_is_not_replayable() -> None:
    assert _assess(config_present=False).reason == "the night's commit has no weekly config configs/weekly.json"
    assert "cannot be read" in _assess(worklist=None).reason
    assert "is empty" in _assess(worklist={"work_items": []}).reason
    assert (
        "unfinished for A"
        in _assess(
            outcomes={
                "outcomes": [{"source_name": "A", "outcome": "absent", "terminal_class": "portfolio_capacity_stop"}]
            }
        ).reason
    )


def test_an_archive_git_still_pads_after_the_tar_ends_is_read_whole(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Found on the real history: Git writes padding after the blocks that end the tar, and a reader
    # that closed the pipe first killed Git with SIGPIPE, so a good archive was reported as failed.
    class ArchiveThenLatePadding(night_replay.subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, args: Any, *rest: Any, **kwargs: Any) -> None:
            if isinstance(args, list) and args[3:5] == ["archive", "--format=tar"]:
                command = " ".join(f"'{arg}'" for arg in args)
                args = ["sh", "-c", f"{command}; sleep 0.3; head -c 200000 /dev/zero"]
            super().__init__(args, *rest, **kwargs)

    monkeypatch.setattr(night_replay.subprocess, "Popen", ArchiveThenLatePadding)

    assert _main(FIRST_NIGHT) == EXIT_IDENTICAL
    assert ": identical (" in capsys.readouterr().out

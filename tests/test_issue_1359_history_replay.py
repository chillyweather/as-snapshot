"""Night Replay of the first half of one past night from Git (#1359).

A small Git repository holds two nights made the way the run server makes
them: Source Captures and extraction artifacts, finalization and the MVP
Pipeline, then a state-update commit and a second one that saves only the
workflow log. After the pipeline, a stand-in for the later stages fills a
description and an ISBN and excludes one book as pure fiction, as
description enrichment does. The repository is built once per test process.
"""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import autoscout.night_replay as night_replay
import autoscout.pipeline as pipeline
from autoscout.codex_workflow import finalize_codex_run
from autoscout.git_envelope import STATE_UPDATE_COMMIT_SUBJECT
from autoscout.night_replay import EXIT_DIFFERS
from autoscout.night_replay import EXIT_IDENTICAL
from autoscout.night_replay import EXIT_NOT_REPLAYABLE
from autoscout.night_replay import EXIT_REFUSED
from autoscout.night_replay import main
from autoscout.pipeline import run_pipeline
from autoscout.state_store import STATE_DATABASE_ENV
from autoscout.state_store import Collection
from autoscout.state_store import export_json
from autoscout.state_store import open_state_store
from autoscout.state_store.sqlite_location import DATABASE_DIR_ENV
from autoscout.state_store.sqlite_location import DEFAULT_DATABASE_DIR
from autoscout.state_store.sqlite_location import default_database_dir
from tests.built_once import built_once
from tests.built_once import without_background_git_maintenance
from tests.state_store_support import seed_state

RUN_DIR = "runs/weekly"
CONFIG = "configs/current-weekly-pilot-live.json"
FIRST_NIGHT = "2026-11-02"
SECOND_NIGHT = "2026-11-03"
SHARED_BOOK = "Shared Ledger"
SHARED_AUTHOR = "Ann Archer"
LATER_EXCLUDED_BOOK = "Quiet Harbour"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout


def _commit_all(repo: Path, subject: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", subject)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _entry(title: str, author: str, url: str, family: str, category: str = "history") -> dict[str, Any]:
    return {
        "title": title,
        "primary_authors": [author],
        "source_url": url,
        "evidence_url": f"{url}/{title.lower().replace(' ', '-').replace(':', '')}",
        "signal_type": family,
        "signal_strength": "major media list",
        "evidence_note": f"{title} is listed with its author on the captured page.",
        "candidate_category": category,
        "publisher": "Harbour Press",
        "publication_year": "2026",
        "short_description": "A metadata-only description for the replay fixture.",
    }


def _source(run_dir: Path, slug: str, name: str, family: str, entries: list[dict[str, Any]], operation: str) -> dict:
    """Write one source's capture and extraction artifact as a night leaves them; return its work item."""
    url = f"https://example.test/{slug}"
    capture_file = f"codex-capture-{slug}.json"
    titles = " ".join(
        f"<li><a href='{entry['evidence_url']}'>{entry['title']}</a> by {entry['primary_authors'][0]}</li>"
        for entry in entries
    )
    _write_json(
        run_dir / capture_file,
        {"source_name": name, "source_url": url, "source_page": url, "html": f"<ul>{titles}</ul>"},
    )
    digest = hashlib.sha256((run_dir / capture_file).read_bytes()).hexdigest()
    extraction_file = f"{slug}-codex-extraction.json"
    _write_json(
        run_dir / extraction_file,
        {
            "source_name": name,
            "source_url": url,
            "operation_id": operation,
            "capture_sha256": digest,
            "entries": entries,
        },
    )
    return {
        "source_name": name,
        "source_url": url,
        "source_family": family,
        "operation_id": operation,
        "capture_sha256": digest,
        "capture_file": capture_file,
        "expected_extraction_file": extraction_file,
        "source_metadata": {"language": "en", "country": "United States"},
    }


def _night(
    repo: Path,
    run_date: str,
    sources: list[tuple[str, str, str, list[dict[str, Any]]]],
    later_stages: Callable[[Path, Any], None] | None = None,
) -> None:
    """Run one night's first half in the repository and commit it as the run server does."""
    run_dir = repo / RUN_DIR
    operation = f"operation-{run_date}"
    items = [_source(run_dir, slug, name, family, entries, operation) for slug, name, family, entries in sources]
    _write_json(
        run_dir / "codex-extraction-worklist.json",
        {"run_date": run_date, "operation_id": operation, "work_items": items, "precollected_sources": []},
    )
    assert finalize_codex_run(run_dir, repo / CONFIG, effective_date=run_date) == 0
    store = open_state_store(run_dir)
    run_pipeline(run_dir / "codex-replay-config.json", run_dir, run_dir, effective_date=run_date, state_store=store)
    if later_stages is not None:
        later_stages(run_dir, store)
    export_json(run_dir)
    _write_json(run_dir / "workflow-log.json", [{"stage": "pipeline", "status": "ok", "run_date": run_date}])
    _commit_all(repo, STATE_UPDATE_COMMIT_SUBJECT)
    _write_json(run_dir / "workflow-log.json", [{"stage": "repository-finalize", "status": "ok", "run_date": run_date}])
    _commit_all(repo, STATE_UPDATE_COMMIT_SUBJECT)


def _later_stages(run_dir: Path, store: Any) -> None:
    """What description enrichment and ISBN completion leave: filled fields and a pure-fiction exclusion."""
    candidates = json.loads((run_dir / "scouting-candidates.json").read_text(encoding="utf-8"))
    kept = []
    exclusions = json.loads((run_dir / "internal-exclusions.json").read_text(encoding="utf-8"))
    for candidate in candidates:
        if candidate["title"] == LATER_EXCLUDED_BOOK:
            exclusions.append(
                {
                    "identity_key": candidate["identity_key"],
                    "title": candidate["title"],
                    "primary_authors": candidate["primary_authors"],
                    "exclusion_reason": "fiction",
                    "exclusion_date": "2026-11-03",
                    "evidence": candidate["source_evidence"],
                }
            )
            continue
        kept.append({**candidate, "content_description": "Описание после обогащения.", "isbn": "9780000000002"})
    _write_json(run_dir / "scouting-candidates.json", kept)
    _write_json(run_dir / "internal-exclusions.json", exclusions)
    history = store.read(Collection.CANDIDATE_HISTORY)
    store.replace(
        Collection.CANDIDATE_HISTORY,
        [
            {**record, "content_description": "Описание после обогащения.", "isbn": "9780000000002"}
            for record in history
        ],
    )


def _build_two_nights(directory: Path) -> None:
    repo = directory / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    without_background_git_maintenance(repo)
    _git(repo, "config", "user.name", "Replay Fixture")
    _git(repo, "config", "user.email", "replay@example.test")
    _write_json(repo / CONFIG, {"run_date": "2026-11-01", "sources": []})
    seed_state(repo / RUN_DIR)
    _write_json(repo / RUN_DIR / "workflow-log.json", [])
    _commit_all(repo, "Start the fixture repository")

    first_list = [
        _entry(SHARED_BOOK, SHARED_AUTHOR, "https://example.test/list-a", "media/curated list"),
        _entry("Lone Lantern", "Bo Baker", "https://example.test/list-a", "media/curated list"),
        _entry("A Novel Thing", "Cy Carver", "https://example.test/list-a", "media/curated list", category="fiction"),
    ]
    ranking = [
        _entry(
            f"{SHARED_BOOK}: Money and Memory", SHARED_AUTHOR, "https://example.test/ranking-b", "bestseller/ranking"
        )
    ]
    _night(
        repo,
        FIRST_NIGHT,
        [
            ("list-a", "Fixture List A", "media/curated list", first_list),
            ("ranking-b", "Fixture Ranking B", "bestseller/ranking", ranking),
        ],
    )
    (repo / "NOTES.md").write_text("A commit between the nights.\n", encoding="utf-8")
    _commit_all(repo, "Change something between the nights")

    second_list = [
        _entry(SHARED_BOOK, SHARED_AUTHOR, "https://example.test/list-a", "media/curated list"),
        _entry(LATER_EXCLUDED_BOOK, "Di Dunmore", "https://example.test/list-a", "media/curated list"),
    ]
    second_ranking = [
        _entry(
            f"{SHARED_BOOK}: Money and Memory", SHARED_AUTHOR, "https://example.test/ranking-b", "bestseller/ranking"
        ),
        _entry("New Meridian", "Ed Ellis", "https://example.test/ranking-b", "bestseller/ranking"),
    ]
    _night(
        repo,
        SECOND_NIGHT,
        [
            ("list-a", "Fixture List A", "media/curated list", second_list),
            ("ranking-b", "Fixture Ranking B", "bestseller/ranking", second_ranking),
        ],
        later_stages=_later_stages,
    )


def _repository() -> Path:
    return built_once("issue-1359-two-nights", _build_two_nights) / "repo"


def _replay(repo: Path, run_date: str) -> int:
    return main([run_date, "--run-dir", RUN_DIR, "--repository", str(repo)])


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


def test_each_recorded_night_replays_identical(capsys: pytest.CaptureFixture[str], connections: list[Any]) -> None:
    repo = _repository()

    for run_date in (FIRST_NIGHT, SECOND_NIGHT):
        assert _replay(repo, run_date) == EXIT_IDENTICAL
        out = capsys.readouterr().out
        assert f"Night {run_date}" in out
        assert "identical" in out
    assert connections == []


def test_fields_and_removals_of_later_stages_are_not_reported(capsys: pytest.CaptureFixture[str]) -> None:
    repo = _repository()
    committed = json.loads(_git(repo, "show", f"HEAD:{RUN_DIR}/scouting-candidates.json"))
    exclusions = json.loads(_git(repo, "show", f"HEAD:{RUN_DIR}/internal-exclusions.json"))
    assert all(candidate["isbn"] == "9780000000002" for candidate in committed)
    assert LATER_EXCLUDED_BOOK in {record["title"] for record in exclusions}

    assert _replay(repo, SECOND_NIGHT) == EXIT_IDENTICAL
    assert "identical" in capsys.readouterr().out


def test_a_planted_change_in_duplicate_handling_names_the_book(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repository()
    monkeypatch.setattr(pipeline, "_match_shared_author_pair", lambda first, second: False)

    assert _replay(repo, FIRST_NIGHT) == EXIT_DIFFERS

    out = capsys.readouterr().out
    assert f"Night {FIRST_NIGHT}" in out
    assert "differs" in out
    assert f"- {SHARED_BOOK} by {SHARED_AUTHOR} [shared ledger|ann archer]" in out
    assert "    candidates: night 1; replay 2" in out
    assert "Lone Lantern" not in out


def test_a_field_on_the_volatile_list_is_ignored(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repository()
    assert night_replay.VOLATILE_FIELDS == frozenset()
    build = pipeline.build_scouting_candidates

    def build_with_another_count(*args: Any, **kwargs: Any) -> Any:
        candidates, exclusions = build(*args, **kwargs)
        for candidate in candidates:
            candidate.data["independent_signal_count"] = 7
        return candidates, exclusions

    monkeypatch.setattr(pipeline, "build_scouting_candidates", build_with_another_count)

    assert _replay(repo, FIRST_NIGHT) == EXIT_DIFFERS
    out = capsys.readouterr().out
    assert "    independent_signal_count: night 1; replay 7" in out
    assert "    history.independent_signal_count: night 1; replay 7" in out

    monkeypatch.setattr(
        night_replay, "VOLATILE_FIELDS", frozenset({"independent_signal_count", "history.independent_signal_count"})
    )
    assert _replay(repo, FIRST_NIGHT) == EXIT_IDENTICAL
    assert "identical" in capsys.readouterr().out


def _repository_snapshot(repo: Path) -> dict[str, str]:
    return {
        "status": _git(repo, "status", "--porcelain", "--ignored", "--untracked-files=all"),
        "refs": _git(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
        "head": _git(repo, "rev-parse", "HEAD"),
        "index": hashlib.sha256((repo / ".git" / "index").read_bytes()).hexdigest(),
        "files": "\n".join(sorted(str(path.relative_to(repo)) for path in repo.rglob("*") if ".git" not in path.parts)),
    }


def _databases() -> list[str]:
    """Every file in the production database directory and in the one this test process selects."""
    return sorted(
        str(path) for directory in (DEFAULT_DATABASE_DIR, default_database_dir()) for path in directory.glob("*")
    )


def test_the_replay_leaves_the_repository_and_the_production_state_store_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repository()
    before = _repository_snapshot(repo)
    production_databases = _databases()
    environment = {name: night_replay.os.environ.get(name) for name in (STATE_DATABASE_ENV, DATABASE_DIR_ENV)}
    replay_dirs = sorted(Path(night_replay.tempfile.gettempdir()).glob("autoscout-night-replay-*"))

    assert _replay(repo, SECOND_NIGHT) == EXIT_IDENTICAL

    capsys.readouterr()
    assert _repository_snapshot(repo) == before
    assert _databases() == production_databases
    assert {name: night_replay.os.environ.get(name) for name in environment} == environment
    assert sorted(Path(night_replay.tempfile.gettempdir()).glob("autoscout-night-replay-*")) == replay_dirs


def test_an_attempt_to_reach_outside_stops_the_replay(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], connections: list[Any]
) -> None:
    repo = _repository()
    proposals = pipeline.agent_proposals_from_collected_evidence

    def proposals_that_reach_out(*args: Any, **kwargs: Any) -> Any:
        # A step that swallows its own failure must still not get a replay through.
        for reach_out in (
            lambda: socket.create_connection(("example.test", 443)),
            lambda: subprocess.run(["codex", "exec", "a model call"], check=False),
        ):
            try:
                reach_out()
            except Exception:
                pass
        return proposals(*args, **kwargs)

    monkeypatch.setattr(pipeline, "agent_proposals_from_collected_evidence", proposals_that_reach_out)

    assert _replay(repo, FIRST_NIGHT) == EXIT_REFUSED

    err = capsys.readouterr().err
    assert "open a connection (('example.test', 443))" in err
    assert "start a process (codex)" in err
    assert connections == []


def test_help_is_printed_in_process(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["--help"])

    assert stopped.value.code == 0
    out = capsys.readouterr().out
    assert out.startswith("usage: replay-night")


def test_a_malformed_date_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["2026-13-01"])

    assert stopped.value.code == EXIT_REFUSED
    assert "YYYY-MM-DD" in capsys.readouterr().err


def test_a_date_without_a_night_is_not_replayable(capsys: pytest.CaptureFixture[str]) -> None:
    # #1360 turned this refusal into the "not replayable" verdict: Git holds no evidence of the date.
    assert _replay(_repository(), "2026-11-05") == EXIT_NOT_REPLAYABLE

    out = capsys.readouterr().out
    assert "Night 2026-11-05: not replayable: Git holds no night of 2026-11-05" in out
    assert "differs" not in out


def test_a_directory_outside_git_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([FIRST_NIGHT, "--repository", str(tmp_path)]) == EXIT_REFUSED

    assert "not a Git repository" in capsys.readouterr().err


def _fail(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("planted failure")


@pytest.mark.parametrize("step", ["_open_private_store", "compare_nights"])
def test_a_failure_outside_the_two_stages_is_a_refusal_not_a_verdict(
    step: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(night_replay, step, _fail)

    assert _replay(_repository(), FIRST_NIGHT) == EXIT_REFUSED

    captured = capsys.readouterr()
    assert "Night " not in captured.out
    assert "RuntimeError: planted failure" in captured.err


def test_an_interrupt_is_not_turned_into_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(night_replay, "compare_nights", interrupt)

    with pytest.raises(KeyboardInterrupt):
        _replay(_repository(), FIRST_NIGHT)

"""Issue #1367: saved results of the PM, PW and Kirkus passes on the Run Tape.

Two nights are recorded once per test process in one Git repository, as the
run server records them: the weekly workflow runs through its entry with fake
pass adapters, the Run Tape records what each pass gave the night, and a
repository adapter commits each night as the state update.

- The first night is a good one: the PM deals pass reads new deals from a
  fake mailbox through the real pass, the PW issue pass writes a result and
  ends partial, and the Kirkus result was produced by the pass's own timer
  before the night, so the night starts no Kirkus pass.
- The second night, two weeks later, is a bad one: the PM pass fails at its
  login, the PW pass collects nothing new, and the Kirkus pass the night
  starts is refused by the site, so all three results are stale and named.

Each night is then replayed with the command, in process, with every pass
answered from the tape: no mailbox, no site and no subscriber link is reached,
and each night comes out identical, naming the same sources. Every deal,
issue and review here is invented.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
from collections.abc import Callable
from collections.abc import Iterator
from datetime import UTC
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from autoscout import kirkus_precollection
from autoscout import pm_precollection
from autoscout import pw_precollection
from autoscout import saved_results
from autoscout import weekly_workflow
from autoscout.night_replay import EXIT_IDENTICAL
from autoscout.night_replay import EXIT_NOT_REPLAYABLE
from autoscout.night_replay import EXIT_TAPE_MISS
from autoscout.night_replay import ReplayTree
from autoscout.night_replay import Verdict
from autoscout.night_replay import main
from autoscout.pm_mailbox import MessageHeader
from autoscout.pm_mailbox import PmMailboxError
from autoscout.pw_issue_parser import parse_pages
from autoscout.run_tape import MANIFEST_FILE
from autoscout.run_tape import REASON_RESULT_NOT_SAVED
from autoscout.run_tape import RUN_TAPE_STAGE
from autoscout.run_tape import SAVED_RESULT
from autoscout.run_tape import STATUS_INCOMPLETE
from autoscout.run_tape import TAPE_DIRECTORY
from autoscout.run_tape import list_taped_nights
from autoscout.run_tape import open_tape
from autoscout.run_tape import open_tape_for_writing
from autoscout.run_tape import saved_result_question
from autoscout.taped_replay import saved_results_unreplayable
from autoscout.weekly_workflow import WeeklyWorkflowAdapters
from autoscout.weekly_workflow import WeeklyWorkflowResult
from autoscout.weekly_workflow import WorkflowOutcome
from autoscout.weekly_workflow import deterministic_adapters
from autoscout.weekly_workflow import run_weekly_workflow
from tests.built_once import built_once
from tests.built_once import without_background_git_maintenance
from tests.pm_deal_fixtures import DAILY_DEALS_SUBJECT
from tests.pm_deal_fixtures import PM_SENDER
from tests.pm_deal_fixtures import deal_text
from tests.pm_deal_fixtures import message
from tests.run_tape_support import needs_vcr
from tests.test_issue_1362_run_tape import _differing
from tests.test_issue_1362_run_tape import _fixture_config
from tests.test_issue_1362_run_tape import _run_artifacts
from tests.test_issue_1363_taped_night_replay import OWNER_POLICY
from tests.test_issue_1363_taped_night_replay import REPOSITORY
from tests.test_issue_1363_taped_night_replay import _repository_root
from tests.test_issue_1363_taped_night_replay import _StateUpdate
from tests.test_issue_1363_taped_night_replay import _watched_outside_calls
from tests.test_kirkus_listing import SOURCE as KIRKUS_SOURCE
from tests.test_kirkus_listing import site

RUN_DIR = "runs/night"
CONFIG = "configs/config.json"
GOOD_NIGHT = date(2026, 10, 13)
BAD_NIGHT = date(2026, 10, 27)
PM_NAME = "Publishers Marketplace Deals"
PW_NAME = "Publishers Weekly Nonfiction Reviews"
KIRKUS_NAME = str(KIRKUS_SOURCE["name"])
ISSUE_DATE = "2026-10-12"
# Invented issue pages: none of this prose may reach a log line, a verdict or the review.
PW_PAGES = [
    """Nonfiction Reviews
History
The Salt Harbours
Ada Example. Imaginary Press, $28 hardcover (240p)
ISBN 978-0-306-40615-7
Entirely invented prose about tidal harbours for testing only. (Jan.)""",
]
PM_TITLE = "THE LANTERN ARCHIVE OF MISTWICK"

# Each mailbox read and site request a replay let through to a pass; a replay must leave it empty.
PASS_CALLS: list[str] = []


def _git(repository: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repository, check=True, capture_output=True, text=True).stdout


# -- The night's configs ---------------------------------------------------------------


def _pass_declaration(family: str, name: str, folder: str, subjects: dict[str, str], sender: str) -> dict[str, Any]:
    return {
        "name": name,
        "contract_family": family,
        "mailbox": {
            "host": "imap.example.test",
            "port": 993,
            "folder": folder,
            "user_env": "AUTOSCOUT_PM_IMAP_USER",
            "password_env": "AUTOSCOUT_PM_IMAP_PASSWORD",
        },
        "senders": [sender],
        "subjects": subjects,
        "max_message_age_days": 14,
        "max_messages_per_pass": 30,
        "collection_file": f"../data/{folder.lower()}/collection.json",
        "attempt_file": f"../data/{folder.lower()}/attempt.json",
        "watermark_file": f"../data/{folder.lower()}/watermark.json",
    }


def _night_configs(configs: Path, *, record: bool = True) -> None:
    """The weekly config with an ordinary source, the PM, PW and Kirkus sources, and the passes' declarations."""
    config_path = _fixture_config(configs, {"record": record})
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["run_date"] = GOOD_NIGHT.isoformat()
    config["sources"] = config["sources"][:1] + [
        {
            "name": PM_NAME,
            "family": "rights/deal",
            "url": "https://www.publishersmarketplace.com/deals/",
            "access_status": "paid",
            "check_frequency": "weekly",
            "language": "en",
            "signal_family": "rights/deal",
            "expected_signal_strength": "rights/deal mention",
            "lifecycle_status": "probation",
            "contract_family": "pm-deal-email",
            "extraction_method": "pm-deal-email-live",
            "pm_collection_file": "../data/pm/collection.json",
            "pm_max_collection_age_days": 8,
            "pm_category_labels": ["History", "Science/Technology"],
        },
        {
            "name": PW_NAME,
            "family": "media/curated list",
            "url": "https://www.publishersweekly.com/pw/reviews/",
            "access_status": "paid",
            "check_frequency": "weekly",
            "language": "en",
            "signal_family": "media/curated list",
            "expected_signal_strength": "minor mention",
            "lifecycle_status": "probation",
            "contract_family": "pw-issue-pdf",
            "extraction_method": "pw-issue-pdf-live",
            "pw_collection_file": "../data/pw/collection.json",
            "pw_max_issue_age_days": 10,
            "pw_excluded_subsections": ["Food & Cooking"],
        },
        {
            **KIRKUS_SOURCE,
            "active": True,
            "access_status": "open",
            "check_frequency": "weekly",
            "extraction_method": "agent-extraction-live",
            "kirkus_collection_file": "../data/kirkus/collection.json",
        },
    ]
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    pm = _pass_declaration("pm-deal-email", PM_NAME, "PM", {"daily_deals": DAILY_DEALS_SUBJECT}, PM_SENDER)
    (configs / "pm-deal-email.json").write_text(json.dumps(pm), encoding="utf-8")
    pw = _pass_declaration("pw-issue-pdf", PW_NAME, "PW", {"issue": "Your (?P<date>.+) Issue"}, "pw@example.test")
    (configs / "pw-issue-pdf.json").write_text(json.dumps(pw), encoding="utf-8")


# -- The fake passes -------------------------------------------------------------------


class _Mailbox:
    """The PM folder: one invented deals email."""

    uidvalidity = 7

    def __init__(self, sent: datetime) -> None:
        self._sent = sent

    def headers_since(self, since: date, senders: tuple[str, ...]) -> list[MessageHeader]:
        PASS_CALLS.append("PM mailbox")
        return [MessageHeader(uid=1, sender=PM_SENDER, subject=DAILY_DEALS_SUBJECT, date=self._sent)]

    def fetch(self, uid: int) -> bytes:
        return message(deal_text(PM_TITLE), sent=self._sent)

    def close(self) -> None:
        pass


class _PmPass:
    """The real PM deals pass over a fake mailbox; on the bad night the login is refused."""

    def __init__(self, night: date, *, refused: bool = False) -> None:
        self._now = datetime(night.year, night.month, night.day, 6, 0, tzinfo=UTC)
        self._refused = refused

    def collect(self, config_path: Path, output_dir: Path, **options: Any) -> dict[str, Any]:
        def opener(*args: Any) -> _Mailbox:
            PASS_CALLS.append("PM login")
            if self._refused:
                raise PmMailboxError("pm_mailbox_credentials", "the invented mailbox refused the login")
            return _Mailbox(self._now)

        return pm_precollection.weekly_stage(
            config_path,
            output_dir,
            opener=opener,
            environ={"AUTOSCOUT_PM_IMAP_USER": "pm@example.test", "AUTOSCOUT_PM_IMAP_PASSWORD": "invented"},
            key_file=output_dir / "no-key-file",
            now=self._now,
            **options,
        )


class _PwPass:
    """The PW issue pass: on the good night it writes one issue and stops early; on the bad night it finds nothing."""

    def __init__(self, *, new_issue: bool) -> None:
        self._new_issue = new_issue

    def collect(self, config_path: Path, output_dir: Path, **options: Any) -> dict[str, Any]:
        PASS_CALLS.append("PW mailbox")
        if not self._new_issue:
            return {"status": "collected", "outcome": "no_new_issue", "issues_new": 0}
        parsed = parse_pages(PW_PAGES, ISSUE_DATE)
        result = {
            "schema_version": 1,
            "rows": parsed.rows,
            "issues": [{"issue_date": ISSUE_DATE, "issue_id": "1002"}],
            "skipped_issues": [],
            "retry_issues": [],
        }
        path = config_path.parent.parent / "data" / "pw" / "collection.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result), encoding="utf-8")
        return {"status": "partial", "stop_reason": pw_precollection.STOP_TIME_BUDGET, "issues_new": 1}


class _KirkusPass:
    """The Kirkus pass the bad night starts: the real pass, refused by the invented site."""

    def collect(self, config_path: Path, output_dir: Path, reference: date, **options: Any) -> dict[str, Any]:
        def refused(url: str) -> dict[str, Any]:
            PASS_CALLS.append("Kirkus request")
            return {"status": 429, "resolved_url": url, "body": ""}

        options.pop("stop_requested", None)
        return kirkus_precollection.weekly_stage(
            config_path, output_dir, reference, fetch=refused, pause=lambda seconds: None, **options
        )


def _kirkus_timer(config_path: Path, night: date) -> None:
    """The Kirkus pass's own timer, before the night: a whole pass over the invented listing."""
    fetch, _, _ = site()
    kirkus_precollection.run_pass(config_path, reference=night, fetch=fetch, pause=lambda seconds: None)


# -- The night -------------------------------------------------------------------------


class _Extraction:
    """Extraction without a model: the ordinary source's book, and each Kirkus row as captured."""

    def fulfill(
        self,
        output_dir: Path,
        *,
        extraction_budget_seconds: float | None = None,
        source_urls: set[str] | None = None,
    ) -> dict[str, Any]:
        worklist = json.loads((output_dir / "codex-extraction-worklist.json").read_text(encoding="utf-8"))
        items = [item for item in worklist["work_items"] if source_urls is None or item["source_url"] in source_urls]
        for item in items:
            artifact = {key: item[key] for key in ("source_name", "source_url", "operation_id", "capture_sha256")}
            artifact["entries"] = self._entries(output_dir, item)
            (output_dir / str(item["expected_extraction_file"])).write_text(json.dumps(artifact), encoding="utf-8")
        return {"status": "ok", "ready_items": len(items), "total_items": len(items)}

    def fulfill_additional(
        self, output_dir: Path, *, source_urls: set[str], extraction_budget_seconds: float
    ) -> dict[str, Any]:
        return self.fulfill(output_dir, extraction_budget_seconds=extraction_budget_seconds, source_urls=source_urls)

    @staticmethod
    def _entries(output_dir: Path, item: dict[str, Any]) -> list[dict[str, Any]]:
        if item["source_name"] != KIRKUS_NAME:
            url = str(item["source_url"]) + "/book"
            return [
                {
                    "title": f"A Book From {item['source_name']}",
                    "primary_authors": ["An Author"],
                    "source_url": url,
                    "evidence_url": url,
                    "evidence_note": "Shortlisted.",
                    "candidate_category": "popular science",
                    "signal_type": "award shortlist",
                    "signal_strength": "shortlist",
                }
            ]
        capture = json.loads((output_dir / str(item["capture_file"])).read_text(encoding="utf-8"))
        return [
            {
                **row,
                "source_url": KIRKUS_SOURCE["url"],
                "signal_type": "media/curated list",
                "signal_strength": "minor mention",
                "candidate_category": "adult nonfiction",
                "evidence_note": "Reviewed book row on the captured coming-soon listing.",
            }
            for row in json.loads(capture["text"])
        ]


class _Clock:
    def __init__(self, night: date) -> None:
        self._night = night

    def today(self) -> date:
        return self._night


def night_adapters(night: date, *, bad: bool = False) -> Callable[[Path], WeeklyWorkflowAdapters]:
    """The adapters of *night* over a checkout; the replay builds them as the night did."""

    def build(root: Path) -> WeeklyWorkflowAdapters:
        adapters = deterministic_adapters()
        adapters.codex = _Extraction()
        adapters.clock = _Clock(night)
        adapters.pm_precollection = _PmPass(night, refused=bad)
        adapters.pw_precollection = _PwPass(new_issue=not bad)
        adapters.kirkus_precollection = _KirkusPass()
        return adapters

    return build


# What each night's run returned, by date, as the recording saw it.
NIGHT_RESULTS: dict[str, WeeklyWorkflowResult] = {}


def _run_night(repository: Path, night: date, *, bad: bool) -> None:
    adapters = night_adapters(night, bad=bad)(repository)
    adapters.repository = _StateUpdate(repository)
    adapters.run_tape_root = repository
    run_dir = repository / RUN_DIR
    with _repository_root(repository):
        result = run_weekly_workflow(repository / CONFIG, run_dir, run_dir, adapters=adapters)
    assert result.outcome is not WorkflowOutcome.INTERVENTION_REQUIRED, result.log[-3:]
    NIGHT_RESULTS[night.isoformat()] = result


def _record_the_nights(directory: Path) -> None:
    repository = directory / "repository"
    (repository / "configs").mkdir(parents=True)
    _git(repository, "init", "-q", "-b", "main")
    without_background_git_maintenance(repository)
    _git(repository, "config", "user.name", "Taped Night")
    _git(repository, "config", "user.email", "taped-night@example.test")
    (repository / ".gitignore").write_text("data/\nruns/extraction-work/\n", encoding="utf-8")
    _night_configs(repository / "configs")
    shutil.copy(REPOSITORY / OWNER_POLICY, repository / OWNER_POLICY)
    _git(repository, "add", "-A")
    _git(repository, "commit", "-q", "-m", "The state the first night starts from")
    _kirkus_timer(repository / CONFIG, GOOD_NIGHT)
    _run_night(repository, GOOD_NIGHT, bad=False)
    _run_night(repository, BAD_NIGHT, bad=True)


def _repository() -> Path:
    return built_once("issue-1367-saved-results", _record_the_nights) / "repository"


def _command(*args: str, repository: Path | None = None) -> list[str]:
    where = repository or _repository()
    return [*args, "--repository", str(where), "--run-dir", RUN_DIR, "--config", CONFIG]


def _tape(night: date, repository: Path | None = None) -> Path:
    taped = {item.night: item for item in list_taped_nights((repository or _repository()) / TAPE_DIRECTORY)}
    start = taped[night.isoformat()].published_start
    assert start is not None
    return start.directory


def _saved(night: date, saved_input: saved_results.SavedInput) -> saved_results.SavedResult:
    call = open_tape(_tape(night)).next_answer(SAVED_RESULT, saved_result_question(saved_input.name))
    assert call is not None, saved_input.name
    return saved_results.SavedResult.from_answer(call.answer)


def _problem_names(result: WeeklyWorkflowResult) -> set[str]:
    return {problem.get("source_name", "") for problem in result.source_problems}


@contextlib.contextmanager
def _replayed_results(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[WeeklyWorkflowResult]]:
    """The result each replayed night's workflow returned."""
    results: list[WeeklyWorkflowResult] = []
    run = weekly_workflow.run_weekly_workflow

    def kept(*args: Any, **kwargs: Any) -> WeeklyWorkflowResult:
        result = run(*args, **kwargs)
        results.append(result)
        return result

    monkeypatch.setattr(weekly_workflow, "run_weekly_workflow", kept)
    yield results


def _rewrite_tape(tape: Path, *, keep: Callable[[str], bool], counted: Callable[[str], bool] | None = None) -> None:
    """Write *tape* again with the saved results of the passes *keep* accepts, its manifest counting those *counted* does."""
    reader = open_tape(tape)
    fields = {key: value for key, value in reader.manifest.items() if key not in {"calls", "stage_counts", "complete"}}
    shutil.rmtree(tape)
    writer = open_tape_for_writing(tape.parent, tape.name, fields)
    for call in reader.calls:
        if call.kind != SAVED_RESULT or keep(call.stage):
            writer.save(
                call.kind,
                call.question,
                call.answer,
                stage=call.stage,
                purpose=call.purpose,
                sent_at=call.sent_at,
                seconds=call.seconds,
            )
    writer.finish(complete=True)
    if counted is not None:
        manifest = json.loads((tape / MANIFEST_FILE).read_text(encoding="utf-8"))
        manifest["stage_counts"] = {
            item.name: {SAVED_RESULT: 1} for item in saved_results.SAVED_INPUTS if counted(item.name)
        }
        (tape / MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")


def _copied_repository(tmp_path: Path) -> Path:
    repository = tmp_path / "repository"
    subprocess.run(["cp", "-a", str(_repository()), str(repository)], check=True)
    return repository


# -- The recorded nights ---------------------------------------------------------------


@needs_vcr
def test_the_manifest_counts_each_pass_s_saved_result_under_the_pass() -> None:
    for night in (GOOD_NIGHT, BAD_NIGHT):
        counts = open_tape(_tape(night)).manifest["stage_counts"]

        assert {item.name: counts[item.name] for item in saved_results.SAVED_INPUTS} == {
            "kirkus-precollection": {SAVED_RESULT: 1},
            "pm-precollection": {SAVED_RESULT: 1},
            "pw-precollection": {SAVED_RESULT: 1},
        }


@needs_vcr
def test_the_good_night_saves_what_each_pass_gave_it_with_the_files_capture_read() -> None:
    pm = _saved(GOOD_NIGHT, saved_results.PM)
    pw = _saved(GOOD_NIGHT, saved_results.PW)
    kirkus = _saved(GOOD_NIGHT, saved_results.KIRKUS)

    assert pm.ran and pm.report is not None and pm.report["outcome"] == "new_deals"
    assert set(pm.files) == {"collection"} and PM_TITLE in str(pm.files["collection"])
    assert pw.ran and pw.report == {"status": "partial", "stop_reason": "pw_time_budget", "issues_new": 1}
    assert set(pw.files) == {"collection"} and "The Salt Harbours" in str(pw.files["collection"])
    # Produced by its own timer before the night: the night started no pass and read the timer's result.
    assert not kirkus.ran and kirkus.report is None
    assert set(kirkus.files) == {"collection", "attempt"}
    assert json.loads(str(kirkus.files["attempt"]))["attempted_date"] == GOOD_NIGHT.isoformat()


@needs_vcr
def test_the_bad_night_saves_each_failure_as_the_pass_gave_it() -> None:
    pm = _saved(BAD_NIGHT, saved_results.PM)
    pw = _saved(BAD_NIGHT, saved_results.PW)
    kirkus = _saved(BAD_NIGHT, saved_results.KIRKUS)

    assert pm.ran and pm.report is not None
    assert (pm.report["status"], pm.report["reason_code"]) == ("not_collected", "pm_mailbox_credentials")
    assert pw.ran and pw.report == {"status": "collected", "outcome": "no_new_issue", "issues_new": 0}
    assert kirkus.ran and kirkus.report is not None
    assert (kirkus.report["status"], kirkus.report["reason_code"]) == ("not_collected", "kirkus_http")
    # The results capture read were the older ones, left from the good night.
    assert pm.files["collection"] == _saved(GOOD_NIGHT, saved_results.PM).files["collection"]
    assert json.loads(str(kirkus.files["attempt"]))["attempted_date"] == BAD_NIGHT.isoformat()


def test_the_nights_name_each_pass_that_failed_was_partial_or_stale() -> None:
    _repository()  # records the nights first, if this process has not yet
    good = NIGHT_RESULTS[GOOD_NIGHT.isoformat()]
    bad = NIGHT_RESULTS[BAD_NIGHT.isoformat()]

    assert PW_NAME in _problem_names(good)
    assert {PM_NAME, PW_NAME, KIRKUS_NAME} <= _problem_names(bad)


# -- Replaying them --------------------------------------------------------------------


@needs_vcr
@pytest.mark.parametrize("night", [GOOD_NIGHT, BAD_NIGHT], ids=["good-night", "bad-night"])
def test_a_replay_feeds_each_pass_its_saved_result_reads_no_mailbox_or_site_and_is_identical(
    night: date, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    command = _command(night.isoformat())  # records the nights first, if this process has not yet
    recorded = NIGHT_RESULTS[night.isoformat()]
    PASS_CALLS.clear()

    with _watched_outside_calls(monkeypatch) as attempts, _replayed_results(monkeypatch) as replayed:
        code = main(command, replay_adapters=night_adapters(night))

    out = capsys.readouterr().out
    assert code == EXIT_IDENTICAL, out
    assert f": {Verdict.IDENTICAL.value} " in out
    # No pass ran: no mailbox was read, no site and no subscriber link reached, nothing left the process.
    assert PASS_CALLS == []
    assert attempts == []
    # Each pass replayed as the same outcome, with the same sources named.
    (result,) = replayed
    assert result.outcome is recorded.outcome
    assert result.source_problems == recorded.source_problems
    # No deal or issue text reaches the verdict.
    assert "synthetic logline" not in out and "invented prose" not in out


@needs_vcr
def test_the_listing_names_the_saved_results_a_tape_holds(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(_command("--list"))

    out = capsys.readouterr().out
    assert code == EXIT_IDENTICAL
    (line,) = [line for line in out.splitlines() if line.startswith(GOOD_NIGHT.isoformat())]
    assert "saved results" in line


@pytest.mark.parametrize(
    "kept",
    [
        pytest.param(frozenset(), id="a-tape-from-before-saved-results"),
        pytest.param(frozenset({"kirkus-precollection", "pw-precollection"}), id="a-tape-without-the-pm-result"),
    ],
)
@needs_vcr
def test_a_tape_that_lacks_a_pass_s_saved_result_is_not_replayable_naming_the_pass(
    kept: frozenset[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = _copied_repository(tmp_path)
    _rewrite_tape(_tape(GOOD_NIGHT, repository), keep=kept.__contains__)
    PASS_CALLS.clear()

    code = main(_command(GOOD_NIGHT.isoformat(), repository=repository), replay_adapters=night_adapters(GOOD_NIGHT))

    out = capsys.readouterr().out
    assert code == EXIT_NOT_REPLAYABLE, out
    (line,) = [line for line in out.splitlines() if f": {Verdict.NOT_REPLAYABLE.value}: " in line]
    assert GOOD_NIGHT.isoformat() in line
    assert "the Publishers Marketplace deals pass (pm-precollection)" in line
    assert ("the Kirkus pre-collection (kirkus-precollection)" in line) is ("kirkus-precollection" not in kept)
    for item in saved_results.SAVED_INPUTS:
        assert (f"({item.name})" in line) is (item.name not in kept)
    # Decided before the workflow ran: no pass was asked anything.
    assert PASS_CALLS == []


@needs_vcr
def test_a_saved_result_the_manifest_counts_but_the_tape_lost_is_a_tape_miss_naming_the_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository = _copied_repository(tmp_path)
    _rewrite_tape(
        _tape(GOOD_NIGHT, repository), keep=lambda stage: stage != "pw-precollection", counted=lambda name: True
    )
    PASS_CALLS.clear()

    code = main(_command(GOOD_NIGHT.isoformat(), repository=repository), replay_adapters=night_adapters(GOOD_NIGHT))

    out = capsys.readouterr().out
    assert code == EXIT_TAPE_MISS, out
    (line,) = [line for line in out.splitlines() if f": {Verdict.TAPE_MISS.value}: " in line]
    assert "at stage pw-precollection: the saved result of the Publishers Weekly issue pass" in line
    assert PASS_CALLS == []


# -- Recording is neutral --------------------------------------------------------------


def _plain_night(root: Path, *, record: bool) -> tuple[WeeklyWorkflowResult, dict[str, bytes]]:
    """The good night in *root*, without Git, with the recorder on or off; its result and its run artifacts."""
    (root / "configs").mkdir(parents=True)
    _night_configs(root / "configs", record=record)
    shutil.copy(REPOSITORY / OWNER_POLICY, root / OWNER_POLICY)
    _kirkus_timer(root / CONFIG, GOOD_NIGHT)
    adapters = night_adapters(GOOD_NIGHT)(root)
    adapters.run_tape_root = root
    run_dir = root / RUN_DIR
    with _repository_root(root):
        result = run_weekly_workflow(root / CONFIG, run_dir, run_dir, adapters=adapters)
    return result, _run_artifacts(run_dir)


def _tape_problems(result: WeeklyWorkflowResult) -> list[tuple[str, str]]:
    return [(entry["status"], entry["reason_code"]) for entry in result.log if entry.get("stage") == RUN_TAPE_STAGE]


@pytest.fixture(scope="module")
def untaped_night(tmp_path_factory: pytest.TempPathFactory) -> tuple[WeeklyWorkflowResult, dict[str, bytes]]:
    return _plain_night(tmp_path_factory.mktemp("night") / "untaped", record=False)


@needs_vcr
def test_saving_the_passes_results_leaves_the_same_night(
    tmp_path: Path, untaped_night: tuple[WeeklyWorkflowResult, dict[str, bytes]]
) -> None:
    untaped, untaped_artifacts = untaped_night
    taped, artifacts = _plain_night(tmp_path, record=True)

    assert (taped.outcome, taped.source_problems) == (untaped.outcome, untaped.source_problems)
    assert _differing(untaped_artifacts, artifacts) == []
    assert _tape_problems(taped) == []
    (tape,) = (tmp_path / TAPE_DIRECTORY).iterdir()
    assert open_tape(tape).complete


@needs_vcr
def test_a_result_that_cannot_be_saved_leaves_the_same_night_and_an_incomplete_tape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    untaped_night: tuple[WeeklyWorkflowResult, dict[str, bytes]],
) -> None:
    untaped, untaped_artifacts = untaped_night

    def unreadable(saved_input: saved_results.SavedInput, config_path: Path) -> dict[str, str | None]:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "an invented unreadable result")

    monkeypatch.setattr(saved_results, "snapshot", unreadable)
    taped, artifacts = _plain_night(tmp_path, record=True)

    assert (taped.outcome, taped.source_problems) == (untaped.outcome, untaped.source_problems)
    assert _differing(untaped_artifacts, artifacts) == []
    assert _tape_problems(taped) == [(STATUS_INCOMPLETE, REASON_RESULT_NOT_SAVED)]
    (tape,) = (tmp_path / TAPE_DIRECTORY).iterdir()
    assert not open_tape(tape).complete


# -- Never outside the replay's checkout -----------------------------------------------


def test_a_pass_whose_files_lie_outside_the_replay_s_checkout_is_never_put_back(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    configs = root / "configs"
    configs.mkdir(parents=True)
    _night_configs(configs)
    config_path = configs / "config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    elsewhere = tmp_path / "elsewhere" / "collection.json"
    next(source for source in config["sources"] if source["name"] == PM_NAME)["pm_collection_file"] = str(elsewhere)
    config_path.write_text(json.dumps(config), encoding="utf-8")
    tree = ReplayTree(root=root, run_dir=root / RUN_DIR, live_config=config_path, night_files=tmp_path / "night")
    counted = {"stage_counts": {item.name: {SAVED_RESULT: 1} for item in saved_results.SAVED_INPUTS}}

    reason = saved_results_unreplayable(counted, tree)
    with pytest.raises(saved_results.SavedResultRefused):
        saved_results.restore(saved_results.PM, config_path, {"collection": "{}"}, root)

    assert "the Publishers Marketplace deals pass (pm-precollection)" in reason
    assert not elsewhere.exists()

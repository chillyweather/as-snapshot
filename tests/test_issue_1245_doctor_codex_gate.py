"""Issue #1245: a resume needs the tools its model pins run on, and no others."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from autoscout import codex_model_pin
from autoscout.codex_model_pin import ModelPinError
from autoscout.codex_model_pin import load_stage_model_pins
from autoscout.codex_recovery import ProductionCodexAdapter
from autoscout.doctor import EXIT_BLOCKED
from autoscout.doctor import EXIT_HEALTHY
from autoscout.doctor import EXIT_RECOVERABLE
from autoscout.doctor import DiagnosisClass
from autoscout.doctor import DoctorSeams
from autoscout.doctor import diagnose
from autoscout.doctor import exit_code_for
from autoscout.doctor import opencode_cli_line
from autoscout.doctor import render_json_report
from autoscout.doctor import render_russian
from autoscout.doctor_recovery import RecoveryAction
from autoscout.doctor_recovery import RecoveryReport
from autoscout.doctor_recovery import RecoverySeams
from autoscout.doctor_recovery import render_recovery_russian
from autoscout.doctor_recovery import run_recovery
from autoscout.json_io import read_json
from autoscout.json_io import write_json
from autoscout.mvp_run_evidence import inspect as inspect_run_evidence
from autoscout.state_store.marker import BACKEND_MARKER_FILE
from autoscout.toolchain_preflight import PIN_FILE_NAME
from autoscout.toolchain_preflight import probe_codex_toolchain
from autoscout.weekly_workflow import WeeklyWorkflow
from autoscout.weekly_workflow import deterministic_adapters
from tests.test_issue_315_retry_blocked import _make_capture_fixture
from tests.test_issue_315_retry_blocked import _make_config
from tests.test_issue_315_retry_blocked import _simulate_failed_operation

NO_CODEX = {"extraction": "opencode-go", "description": "opencode-go", "adjudication": "opencode-cli"}
ROLES = tuple(NO_CODEX)


def _interrupted(tmp_path: Path) -> tuple[Path, Path]:
    config = _make_config(tmp_path)
    _make_capture_fixture(tmp_path)
    output = tmp_path / "run"
    output.mkdir()
    _simulate_failed_operation(output, config, tmp_path)
    return config, output


def _pin_file(tmp_path: Path, backends: dict[str, str]) -> Path:
    """A pin file shaped like the shipped one: a codex-cli default that every entry overrides."""
    document: dict[str, Any] = {"backend": "codex-cli"}
    for role, backend in backends.items():
        document[role] = {"model": "some-model", "reasoning_effort": "high", "backend": backend}
    path = tmp_path / "pins.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _missing_codex() -> dict[str, Any]:
    return {"codex_available": False, "error": "codex_not_on_path"}


def _never() -> Any:
    raise AssertionError("must not be called")


def _seams(pin_path: Path | None = None, **overrides: Any) -> DoctorSeams:
    values: dict[str, Any] = {
        "today": lambda: date(2026, 7, 13),
        "repo_inspect": lambda _allowlist: {"status": "ok", "branch": "main"},
        "guard_status": lambda: {"guard_exists": False},
        "model_pins": None if pin_path is None else lambda: load_stage_model_pins(pin_path),
        "codex_probe": _missing_codex,
        "codex_compat_probe": _never,
        "opencode_binary": lambda: "/somewhere/opencode",
    }
    return DoctorSeams(**{**values, **overrides})


def test_no_codex_pin_resumes_without_checking_codex(tmp_path):
    config, output = _interrupted(tmp_path)

    report = diagnose(config, output, seams=_seams(_pin_file(tmp_path, NO_CODEX), codex_probe=_never))

    assert report.diagnosis is DiagnosisClass.RESUMABLE_OPERATION
    assert exit_code_for(report) == EXIT_RECOVERABLE
    assert "opencode_cli" not in report.facts


def test_recovery_resumes_without_codex_when_no_pin_needs_it(tmp_path):
    config, output = _interrupted(tmp_path)
    seams = RecoverySeams(doctor_seams=_seams(_pin_file(tmp_path, NO_CODEX)))

    report, code = run_recovery(config, output, None, seams=seams)

    assert (report.phase, code) == ("preview", 3)
    assert report.plan["action"] == "resume-weekly"


def test_the_default_pin_file_decides_when_no_pins_are_injected(tmp_path, monkeypatch):
    config, output = _interrupted(tmp_path)
    _use_default_pin(monkeypatch, _pin_file(tmp_path, NO_CODEX))

    report = diagnose(config, output, seams=_seams(codex_probe=_never))

    assert report.diagnosis is DiagnosisClass.RESUMABLE_OPERATION


@pytest.mark.parametrize("role", ROLES)
def test_one_role_on_codex_needs_codex(tmp_path, role):
    config, output = _interrupted(tmp_path)
    pins = _pin_file(tmp_path, {**NO_CODEX, role: "codex-cli"})

    report = diagnose(config, output, seams=_seams(pins))

    assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE
    assert exit_code_for(report) == EXIT_BLOCKED
    assert report.facts["error"] == "codex_not_on_path"
    assert "Codex" in report.recommended_action


@pytest.mark.parametrize("role", ROLES)
def test_one_role_on_codex_needs_a_compatible_codex(tmp_path, role):
    config, output = _interrupted(tmp_path)
    pins = _pin_file(tmp_path, {**NO_CODEX, role: "codex-cli"})
    seams = _seams(
        pins,
        codex_probe=lambda: {"codex_available": True, "codex_version": "0.1.0"},
        codex_compat_probe=lambda: {"codex_compatible": False, "codex_missing_flags": ["--sandbox"]},
    )

    report = diagnose(config, output, seams=seams)

    assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE
    assert report.facts["error"] == "codex_incompatible_version"
    assert report.facts["codex_missing_flags"] == ["--sandbox"]


def test_adjudication_without_its_own_entry_follows_the_description_pin(tmp_path):
    config, output = _interrupted(tmp_path)
    pins = _pin_file(tmp_path, {"extraction": "opencode-go", "description": "codex-cli"})

    report = diagnose(config, output, seams=_seams(pins, opencode_binary=_never))

    assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE


def _unreadable_lookup() -> str | None:
    raise PermissionError(13, "Permission denied", "/home/someone/.opencode/bin/opencode")


@pytest.mark.parametrize("find_binary", [lambda: None, _unreadable_lookup])
def test_a_missing_opencode_cli_is_reported_and_does_not_block(tmp_path, find_binary):
    config, output = _interrupted(tmp_path)
    pins = _pin_file(tmp_path, NO_CODEX)
    found = diagnose(config, output, seams=_seams(pins))

    missing = diagnose(config, output, seams=_seams(pins, opencode_binary=find_binary))

    fact = {"status": "missing", "reason_code": "opencode_cli_missing", "role": "adjudication"}
    assert missing.facts == {**found.facts, "opencode_cli": fact}
    assert json.loads(render_json_report(missing))["facts"]["opencode_cli"] == fact
    # The report differs from the one with the binary by one informational line.
    assert missing.to_dict() == {**found.to_dict(), "facts": missing.facts}
    lines = render_russian(missing).splitlines()
    assert lines.count(opencode_cli_line()) == 1
    assert [line for line in lines if line != opencode_cli_line()] == render_russian(found).splitlines()


@pytest.mark.parametrize("missing", [True, False])
def test_the_recovery_preview_names_a_missing_opencode_cli_before_the_question(tmp_path, missing):
    config, output = _interrupted(tmp_path)
    binary = None if missing else "/somewhere/opencode"
    seams = RecoverySeams(doctor_seams=_seams(_pin_file(tmp_path, NO_CODEX), opencode_binary=lambda: binary))

    report, code = run_recovery(config, output, None, seams=seams)

    assert (report.phase, code) == ("preview", 3)
    expected = [report.diagnosis["verdict"], report.plan["summary"], report.plan["confirmation_question"]]
    if missing:
        expected.insert(2, opencode_cli_line())
    assert render_recovery_russian(report).splitlines() == expected


def test_a_preview_that_offers_no_resume_does_not_name_the_opencode_cli():
    report = RecoveryReport(
        phase="preview",
        diagnosis={"verdict": "v", "facts": {"opencode_cli": {"status": "missing"}}},
        plan={"action": RecoveryAction.COMPLETE_LOCALLY.value, "summary": "s", "confirmation_question": "q"},
    )

    assert render_recovery_russian(report).splitlines() == ["v", "s", "q"]


def _intervention_without_capture(tmp_path: Path) -> tuple[Path, Path]:
    """A run that stopped for intervention and left no current capture to resume from."""
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"run_date": "2026-07-13", "sources": []}), encoding="utf-8")
    output = tmp_path / "run"
    output.mkdir()
    log = [
        {"stage": "capture", "status": "ok", "at": "2026-07-13T00:00:00Z"},
        {"stage": "codex", "status": "failed", "at": "2026-07-13T00:01:00Z"},
        {"stage": "terminal", "status": "intervention-required", "at": "2026-07-13T00:02:00Z"},
    ]
    (output / "workflow-log.json").write_text(json.dumps(log), encoding="utf-8")
    return config, output


def test_the_fact_survives_a_diagnosis_other_than_resumable(tmp_path):
    """An interrupted run whose capture is no longer current also asks what its tools are."""
    config, output = _intervention_without_capture(tmp_path)

    report = diagnose(config, output, seams=_seams(_pin_file(tmp_path, NO_CODEX), opencode_binary=lambda: None))

    assert report.diagnosis is DiagnosisClass.SOURCE_FAILURE
    assert report.facts["opencode_cli"]["status"] == "missing"


def test_opencode_is_not_looked_for_when_adjudication_is_on_codex(tmp_path):
    config, output = _interrupted(tmp_path)
    seams = _seams(
        _pin_file(tmp_path, {**NO_CODEX, "adjudication": "codex-cli"}),
        codex_probe=lambda: {"codex_available": True},
        codex_compat_probe=lambda: {"codex_compatible": True},
        opencode_binary=_never,
    )

    report = diagnose(config, output, seams=seams)

    assert report.diagnosis is DiagnosisClass.RESUMABLE_OPERATION
    assert "opencode_cli" not in report.facts


def _unusable_pin(tmp_path: Path, kind: str) -> Path:
    path = tmp_path / "pins.json"
    if kind == "directory":
        path.mkdir()
    elif kind == "not-json":
        path.write_text("{", encoding="utf-8")
    elif kind == "not-an-object":
        path.write_text("[]", encoding="utf-8")
    elif kind == "no-extraction":
        _pin_file(tmp_path, {"description": "opencode-go", "adjudication": "opencode-cli"})
    elif kind == "unknown-backend":
        _pin_file(tmp_path, {**NO_CODEX, "description": "no-such-backend"})
    elif kind == "adjudication-without-web-search":
        _pin_file(tmp_path, {**NO_CODEX, "adjudication": "opencode-go"})
    return path


@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "directory",
        "not-json",
        "not-an-object",
        "no-extraction",
        "unknown-backend",
        "adjudication-without-web-search",
    ],
)
@pytest.mark.parametrize("injected", [True, False])
def test_an_unusable_pin_file_blocks_and_is_named(tmp_path, monkeypatch, kind, injected):
    config, output = _interrupted(tmp_path)
    pins = _unusable_pin(tmp_path, kind)
    if not injected:
        _use_default_pin(monkeypatch, pins)

    seams = _seams(pins if injected else None, codex_probe=_never, opencode_binary=_never)
    report = diagnose(config, output, seams=seams)

    assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE
    assert exit_code_for(report) == EXIT_BLOCKED
    assert PIN_FILE_NAME in report.verdict and PIN_FILE_NAME in report.recommended_action
    assert report.facts["error"] == "codex_model_pin_invalid"
    for text in (render_russian(report), render_json_report(report)):
        # Nobody is told to install Codex, and no local path is shown.
        assert "Codex" not in text
        assert str(tmp_path) not in text


@pytest.mark.parametrize("resumable", [True, False])
@pytest.mark.parametrize("flagged", [True, False])
def test_a_credential_leak_wins_over_an_unusable_pin_file_when_nothing_can_resume(tmp_path, resumable, flagged):
    config, output = _interrupted(tmp_path) if resumable else _intervention_without_capture(tmp_path)
    if flagged:
        (output / BACKEND_MARKER_FILE).write_text("ghp_" + "FAKE1234" * 5, encoding="utf-8")

    report = diagnose(config, output, seams=_seams(_unusable_pin(tmp_path, "not-json")))

    if flagged and not resumable:
        assert report.diagnosis is DiagnosisClass.ARTIFACT_FAILURE
        assert report.facts["flagged_artifacts"] == [BACKEND_MARKER_FILE]
    else:
        assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE
        assert report.facts["error"] == "codex_model_pin_invalid"


def test_stage_zero_refuses_the_pin_file_the_doctor_refuses(tmp_path, monkeypatch):
    """The doctor must not offer a resume Stage 0 would stop, nor block one for another reason."""
    monkeypatch.setattr(codex_model_pin, "DEFAULT_PIN_PATH", tmp_path / "missing.json")
    config, output = _interrupted(tmp_path)

    report = diagnose(config, output, seams=_seams(codex_probe=_never))
    stage_zero = probe_codex_toolchain()

    assert stage_zero["status"] == "fail"
    assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE
    assert report.facts["error"] == stage_zero["reason_code"]


def _cut_off_with_a_validated_artifact(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A run cut off after a valid capture and one extraction: stamped log, no terminal entry."""
    config, output = _interrupted(tmp_path)
    worklist = read_json(output / "codex-extraction-worklist.json", default=None)
    item = worklist["work_items"][0]
    extraction = output / item["expected_extraction_file"]
    identity = {key: item[key] for key in ("source_name", "source_url", "operation_id", "capture_sha256")}
    write_json(extraction, {**identity, "entries": []})
    marker = read_json(output / "codex-workflow-resume.json", default=None)
    marker["validated_artifacts"] = [
        {
            "source_url": item["source_url"],
            "capture_file": item["capture_file"],
            "expected_extraction_file": item["expected_extraction_file"],
            "run_id": item["operation_id"],
            "artifact_sha256": hashlib.sha256(extraction.read_bytes()).hexdigest(),
        }
    ]
    write_json(output / "codex-workflow-resume.json", marker)
    stamp = {"operation_id": item["operation_id"], "at": "2026-07-13T00:00:00Z"}
    write_json(
        output / "workflow-log.json",
        [{"stage": "operation-start", "status": "ok", **stamp}, {"stage": "capture", "status": "ok", **stamp}],
    )
    return config, output, extraction


def _use_default_pin(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Make *path* the pin file that a run and the doctor read, with no seam injected."""
    monkeypatch.setattr(codex_model_pin, "DEFAULT_PIN_PATH", path)


def _use_unusable_default_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    _use_default_pin(monkeypatch, _unusable_pin(tmp_path, kind))
    with pytest.raises(ModelPinError):
        ProductionCodexAdapter()


@pytest.mark.parametrize("kind", ["missing", "not-json", "no-extraction"])
def test_a_cut_off_run_with_an_unusable_pin_file_blocks_and_names_it(tmp_path, monkeypatch, kind):
    """No terminal entry: only a capture judged current makes the doctor look at the pins."""
    config, output, _ = _cut_off_with_a_validated_artifact(tmp_path)
    _use_unusable_default_pin(tmp_path, monkeypatch, kind)

    report = diagnose(config, output, seams=_seams(codex_probe=_never, opencode_binary=_never))

    assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE
    assert exit_code_for(report) == EXIT_BLOCKED
    assert PIN_FILE_NAME in report.verdict
    assert report.facts["pin_file"] == PIN_FILE_NAME
    assert str(tmp_path) not in render_json_report(report)


def test_a_cut_off_run_resumes_on_the_pin_file_a_run_reads(tmp_path, monkeypatch):
    config, output, _ = _cut_off_with_a_validated_artifact(tmp_path)
    _use_default_pin(monkeypatch, _pin_file(tmp_path, NO_CODEX))

    report = diagnose(config, output, seams=_seams(codex_probe=_never))

    assert report.diagnosis is DiagnosisClass.RESUMABLE_OPERATION


@pytest.mark.parametrize("kind", ["missing", "not-json"])
def test_capture_evidence_does_not_depend_on_the_pin_file(tmp_path, monkeypatch, kind):
    config, output, extraction = _cut_off_with_a_validated_artifact(tmp_path)
    with_pins = inspect_run_evidence(output, config, date(2026, 7, 13))
    _use_unusable_default_pin(tmp_path, monkeypatch, kind)

    without_pins = inspect_run_evidence(output, config, date(2026, 7, 13))

    assert without_pins.capture_current
    assert extraction.resolve() in without_pins.allowlist
    assert without_pins == with_pins


@pytest.mark.parametrize("kind", ["missing", "not-json"])
@pytest.mark.parametrize("tampered", ["capture", "extraction", "extraction-with-its-digest"])
def test_tampered_evidence_is_refused_without_a_usable_pin_file(tmp_path, monkeypatch, kind, tampered):
    config, output, extraction = _cut_off_with_a_validated_artifact(tmp_path)
    _use_unusable_default_pin(tmp_path, monkeypatch, kind)
    if tampered == "capture":
        capture = output / "codex-capture-test-source.json"
        capture.write_text(capture.read_text(encoding="utf-8") + " ", encoding="utf-8")
    else:
        write_json(extraction, {**read_json(extraction, default=None), "source_name": "Another Source"})
    if tampered == "extraction-with-its-digest":
        # Only the artifact's own validation can refuse this one.
        marker = read_json(output / "codex-workflow-resume.json", default=None)
        marker["validated_artifacts"][0]["artifact_sha256"] = hashlib.sha256(extraction.read_bytes()).hexdigest()
        write_json(output / "codex-workflow-resume.json", marker)

    evidence = inspect_run_evidence(output, config, date(2026, 7, 13))

    assert not evidence.capture_current
    assert evidence.allowlist == frozenset()


@pytest.mark.parametrize("kind", ["missing", "not-json"])
def test_a_retry_with_an_unusable_pin_file_stops_at_stage_zero(tmp_path, monkeypatch, kind):
    """The capture counts as current, so only Stage 0 keeps the run from its resume work."""
    config, output, _ = _cut_off_with_a_validated_artifact(tmp_path)
    _use_unusable_default_pin(tmp_path, monkeypatch, kind)

    class NoWork:
        def prepare(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("must not capture")

        def fulfill(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("must not extract")

    class Clock:
        def today(self) -> date:
            return date(2026, 7, 13)

    adapters = deterministic_adapters()
    adapters.capture = adapters.codex = NoWork()
    adapters.clock = Clock()
    adapters.stage_zero_codex_probe = probe_codex_toolchain

    result = WeeklyWorkflow(adapters).run(config, output)

    assert result.failed_stage == "toolchain-preflight"
    assert result.run_summary["toolchain_preflight"]["codex"]["reason_code"] == "codex_model_pin_invalid"


def _completed_but_unsaved(tmp_path: Path) -> tuple[Path, Path]:
    """A completed run whose captures are current and whose repository finalization failed."""
    config, output, _ = _cut_off_with_a_validated_artifact(tmp_path)
    log = read_json(output / "workflow-log.json", default=None)
    stamp = {"operation_id": log[0]["operation_id"], "at": "2026-07-13T00:10:00Z"}
    log += [
        {"stage": "outcome-candidate", "status": "completed/no-attention", **stamp},
        {"stage": "repository-finalize", "status": "push_failed", **stamp},
        {"stage": "terminal", "status": "completed/no-attention", **stamp},
    ]
    write_json(output / "workflow-log.json", log)
    return config, output


def _make_stale(output: Path) -> None:
    capture = output / "codex-capture-test-source.json"
    capture.write_text(capture.read_text(encoding="utf-8") + " ", encoding="utf-8")


NO_PROBES = {"codex_probe": _never, "opencode_binary": _never}


@pytest.mark.parametrize("kind", ["missing", "not-json"])
@pytest.mark.parametrize("review", [True, False])
def test_a_current_unsaved_run_with_an_unusable_pin_file_offers_no_retry(tmp_path, monkeypatch, kind, review):
    config, output = _completed_but_unsaved(tmp_path)
    if review:
        (output / "weekly-review.html").write_text("<html></html>", encoding="utf-8")
    _use_unusable_default_pin(tmp_path, monkeypatch, kind)

    report = diagnose(config, output, seams=_seams(**NO_PROBES))
    recovery, code = run_recovery(config, output, None, seams=RecoverySeams(doctor_seams=_seams(**NO_PROBES)))

    assert report.diagnosis is DiagnosisClass.TOOL_INCOMPATIBLE
    assert exit_code_for(report) == EXIT_BLOCKED
    assert PIN_FILE_NAME in report.verdict and PIN_FILE_NAME in report.recommended_action
    assert report.facts["error"] == "codex_model_pin_invalid"
    assert report.facts["pin_file"] == PIN_FILE_NAME
    assert report.facts["finalize_status"] == ["push_failed"]
    # The results exist and are not saved; only an existing review is offered.
    assert report.verdict.startswith("Результаты поиска готовы, но не удалось сохранить")
    assert not report.results_saved
    assert report.review_available is review
    assert (recovery.plan["action"], code) == ("blocked", EXIT_BLOCKED)
    for text in (render_russian(report), render_json_report(report)):
        assert "Codex" not in text
        assert str(tmp_path) not in text


def test_a_current_unsaved_run_with_a_usable_pin_file_offers_the_retry_without_a_tool_check(tmp_path, monkeypatch):
    config, output = _completed_but_unsaved(tmp_path)
    _use_default_pin(monkeypatch, _pin_file(tmp_path, {**NO_CODEX, "extraction": "codex-cli"}))

    report = diagnose(config, output, seams=_seams(**NO_PROBES))
    recovery, code = run_recovery(config, output, None, seams=RecoverySeams(doctor_seams=_seams(**NO_PROBES)))

    assert report.diagnosis is DiagnosisClass.PERSISTENCE_FAILURE
    assert report.facts["is_current_operation"]
    assert "opencode_cli" not in report.facts
    assert (recovery.plan["action"], code) == ("resume-weekly", 3)


@pytest.mark.parametrize("usable", [True, False])
def test_a_stale_unsaved_run_is_escalated_without_reading_the_pins(tmp_path, monkeypatch, usable):
    config, output = _completed_but_unsaved(tmp_path)
    _make_stale(output)
    pins = _pin_file(tmp_path, NO_CODEX) if usable else _unusable_pin(tmp_path, "not-json")
    _use_default_pin(monkeypatch, pins)

    report = diagnose(config, output, seams=_seams(**NO_PROBES))
    unread = diagnose(config, output, seams=_seams(model_pins=_never, **NO_PROBES))
    recovery, code = run_recovery(config, output, None, seams=RecoverySeams(doctor_seams=_seams(**NO_PROBES)))

    assert report.diagnosis is DiagnosisClass.PERSISTENCE_FAILURE
    assert not report.facts["is_current_operation"]
    assert report.to_dict() == unread.to_dict()
    assert "вручную" in report.recommended_action
    assert (recovery.plan["action"], code) == ("blocked", EXIT_BLOCKED)


def test_without_a_run_to_resume_no_pin_or_tool_is_read(tmp_path):
    config = _make_config(tmp_path)
    output = tmp_path / "run"
    output.mkdir()

    report = diagnose(config, output, seams=_seams(model_pins=_never, codex_probe=_never, opencode_binary=_never))

    assert report.diagnosis is DiagnosisClass.HEALTHY
    assert exit_code_for(report) == EXIT_HEALTHY

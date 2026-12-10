"""Issue #1065: extraction and the description stages moved to OpenCode Go; adjudication did not.

These tests read the real ``configs/codex-model-pin.json``.  The extraction
entry must cite a committed PASS qualification report for exactly the model,
effort and backend it names.  The description entry moved on 2026-11-26
ahead of its blind review, so it cites no report.  Adjudication searches the
web, which only the Codex CLI offers, so it stays there on its own entry.
"""

from __future__ import annotations

import json

from autoscout.codex_model_pin import DEFAULT_PIN_PATH
from autoscout.codex_model_pin import OPENCODE_CLI_BACKEND
from autoscout.codex_model_pin import OPENCODE_GO_BACKEND
from autoscout.codex_model_pin import load_adjudication_model_pin
from autoscout.codex_model_pin import load_description_model_pin
from autoscout.codex_model_pin import load_extraction_model_pin
from autoscout.repository_root import repository_root


def _extraction_entry() -> dict:
    return json.loads(DEFAULT_PIN_PATH.read_text(encoding="utf-8"))["extraction"]


def test_extraction_is_pinned_to_deepseek_flash_on_opencode_go() -> None:
    pin = load_extraction_model_pin()

    assert (pin.backend, pin.model, pin.reasoning_effort) == (OPENCODE_GO_BACKEND, "deepseek-v4.1-flash", "high")


def test_the_extraction_pin_cites_a_committed_pass_report_for_the_same_model_effort_and_backend() -> None:
    pin = load_extraction_model_pin()
    report_path = repository_root() / _extraction_entry()["qualification_report"]

    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    candidate = report["candidate"]
    assert report["verdict"] == "PASS"
    assert (candidate["model"], candidate["reasoning_effort"], candidate["backend"]) == (
        pin.model,
        pin.reasoning_effort,
        pin.backend,
    )


def test_the_description_stages_are_pinned_to_deepseek_flash_on_opencode_go() -> None:
    pin = load_description_model_pin()

    assert (pin.backend, pin.model, pin.reasoning_effort) == (OPENCODE_GO_BACKEND, "deepseek-v4.1-flash", "high")


def test_adjudication_resolves_to_its_own_entry_on_the_opencode_cli() -> None:
    document = json.loads(DEFAULT_PIN_PATH.read_text(encoding="utf-8"))
    adjudication = load_adjudication_model_pin()

    assert document["adjudication"]["backend"] == OPENCODE_CLI_BACKEND
    assert (adjudication.backend, adjudication.model, adjudication.reasoning_effort) == (
        OPENCODE_CLI_BACKEND,
        "deepseek-v4.1-flash",
        "high",
    )

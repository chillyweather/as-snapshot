"""Issue #1432: AutoScout keeps its own copy of the OpenCode binary, apart from the operator's.

The copy is looked for first; without it the old order holds (PATH, then the
installer's path).  Every binary here is a small shell script that prints a
version and records that it was asked.  No real OpenCode runs and nothing
reaches the network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autoscout import model_client as client_module
from autoscout.codex_model_pin import CodexModelPin
from autoscout.model_client import ModelCallResult
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelFailure
from autoscout.model_client import ModelRequest
from autoscout.model_client import OpenCodeCliClient
from autoscout.toolchain_preflight import MODEL_TOOLCHAIN_HEALTHY
from autoscout.toolchain_preflight import OPENCODE_CLI_MISSING
from autoscout.toolchain_preflight import OPENCODE_CLI_VERSION_UNVERIFIED
from autoscout.toolchain_preflight import probe_codex_toolchain

VERIFIED = "2.4.2"
UNVERIFIED = "2.4.6"
CLI_PIN = CodexModelPin("deepseek-v4.1-flash", "high", "test", backend="opencode-cli")
GO_PIN = CodexModelPin("deepseek-v4.1-flash", "high", "test", backend="opencode-go")


def write_binary(path: Path, version: str, *, executable: bool = True) -> Path:
    """A fake ``opencode`` that prints *version* and appends to ``asked`` beside itself."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho x >> "${{0%/*}}/asked"\necho "opencode v{version}"\n', encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return path


def asked(binary: Path) -> bool:
    return (binary.parent / "asked").exists()


@pytest.fixture
def places(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """AutoScout's place, a PATH directory and the installer's place, all empty at first."""
    found = {
        "copy": tmp_path / "share" / "autoscout" / "opencode" / "opencode",
        "path": tmp_path / "path-bin" / "opencode",
        "installer": tmp_path / "installer" / "bin" / "opencode",
    }
    (tmp_path / "path-bin").mkdir()
    monkeypatch.setattr(client_module, "OPENCODE_CLI_AUTOSCOUT_COPY", found["copy"])
    monkeypatch.setattr(client_module, "OPENCODE_CLI_FALLBACK", found["installer"])
    monkeypatch.setattr(client_module, "OPENCODE_CLI_NAME", "opencode")
    monkeypatch.setenv("PATH", str(tmp_path / "path-bin"))
    return found


def request(tmp_path: Path) -> ModelRequest:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    (work / "schema.json").write_text('{"type": "object"}', encoding="utf-8")
    return ModelRequest(
        prompt="Adjudicate.",
        response_path=work / "response.json",
        model="deepseek-v4.1-flash",
        reasoning_effort="high",
        working_dir=work,
        output_schema_path=work / "schema.json",
        web_search=True,
    )


def run_client(tmp_path: Path) -> ModelCallResult:
    # No Exa key: a call past the version check stops at the key, before any model runs.
    client = OpenCodeCliClient(exa_key_file=tmp_path / "no-exa.env")
    return client.run(request(tmp_path), timeout=30)


# -- Which binary is found ----------------------------------------------------------


def test_autoscout_copy_is_found_before_the_one_on_path(places: dict[str, Path]) -> None:
    copy = write_binary(places["copy"], VERIFIED)
    write_binary(places["path"], UNVERIFIED)
    write_binary(places["installer"], UNVERIFIED)

    assert client_module.opencode_cli_binary() == str(copy)
    assert client_module.opencode_cli_found() == (str(copy), "autoscout_copy")


def test_without_a_copy_the_order_is_path_then_installer_then_none(places: dict[str, Path]) -> None:
    assert client_module.opencode_cli_found() == (None, "")
    assert client_module.opencode_cli_binary() is None

    installer = write_binary(places["installer"], VERIFIED)
    assert client_module.opencode_cli_found() == (str(installer), "installer")

    on_path = write_binary(places["path"], VERIFIED)
    assert client_module.opencode_cli_found() == (str(on_path), "path")
    assert client_module.opencode_cli_binary() == str(on_path)


def test_a_copy_that_is_not_executable_is_ignored(places: dict[str, Path]) -> None:
    write_binary(places["copy"], VERIFIED, executable=False)
    on_path = write_binary(places["path"], VERIFIED)

    assert client_module.opencode_cli_found() == (str(on_path), "path")


# -- The client judges the copy -----------------------------------------------------


def test_the_client_checks_the_copys_version_not_the_one_on_path(tmp_path: Path, places: dict[str, Path]) -> None:
    copy = write_binary(places["copy"], VERIFIED)
    on_path = write_binary(places["path"], UNVERIFIED)

    result = run_client(tmp_path)

    assert result.failure is not ModelFailure.CLI_VERSION_UNVERIFIED
    assert result.failure is ModelFailure.SEARCH_KEY_MISSING
    assert asked(copy)
    assert not asked(on_path)


def test_an_unverified_copy_is_refused_even_with_a_verified_one_on_path(
    tmp_path: Path, places: dict[str, Path]
) -> None:
    copy = write_binary(places["copy"], UNVERIFIED)
    on_path = write_binary(places["path"], VERIFIED)

    result = run_client(tmp_path)

    assert result.status is ModelCallStatus.NOT_STARTED
    assert result.failure is ModelFailure.CLI_VERSION_UNVERIFIED
    assert "autoscout_copy" in result.stderr
    assert asked(copy)
    assert not asked(on_path)


# -- Stage 0 evidence ---------------------------------------------------------------


def _no_codex(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("Stage 0 must not touch Codex here")


def stage_zero() -> dict[str, Any]:
    """Stage 0 with the real binary lookup: no ``opencode_cli_version_fn`` is injected."""
    from autoscout.model_client import CatalogLookup

    listed = CatalogLookup(readable=True, listed=True, efforts=("high",), training=False)
    return probe_codex_toolchain(
        codex_version_fn=_no_codex,
        features_fn=_no_codex,
        global_model_fn=_no_codex,
        exec_fn=_no_codex,
        description_exec_fn=_no_codex,
        pin_fn=lambda: GO_PIN,
        description_pin_fn=lambda: GO_PIN,
        adjudication_pin_fn=lambda: CLI_PIN,
        opencode_catalog_fn=lambda _pin, **_kwargs: listed,
        opencode_probe_fn=lambda _pin: ModelCallResult(ModelCallStatus.ANSWERED, payload={"ok": True}),
        exa_key_fn=lambda: ("exa-sentinel", ""),
    )


def assert_no_local_path(result: dict[str, Any], tmp_path: Path) -> None:
    text = json.dumps(result)
    assert str(tmp_path) not in text
    assert str(Path.home()) not in text


@pytest.mark.parametrize("place", ["copy", "path", "installer"])
def test_stage_zero_names_the_class_of_binary_found(place: str, tmp_path: Path, places: dict[str, Path]) -> None:
    write_binary(places[place], VERIFIED)

    result = stage_zero()

    assert (result["status"], result["reason_code"]) == ("pass", MODEL_TOOLCHAIN_HEALTHY)
    evidence = result["detail"]["opencode_cli"]
    assert evidence["binary"] == {"copy": "autoscout_copy", "path": "path", "installer": "installer"}[place]
    assert evidence["cli_version"] == f"opencode v{VERIFIED}"
    assert evidence["check"] == "ready"
    assert_no_local_path(result, tmp_path)


def test_stage_zero_judges_the_copy_and_names_it_when_unverified(tmp_path: Path, places: dict[str, Path]) -> None:
    write_binary(places["copy"], UNVERIFIED)
    write_binary(places["path"], VERIFIED)

    result = stage_zero()

    # Informational, as before: ``unknown`` never stops the weekly run.
    assert (result["status"], result["reason_code"]) == ("unknown", OPENCODE_CLI_VERSION_UNVERIFIED)
    assert result["detail"]["opencode_cli"]["binary"] == "autoscout_copy"
    assert "autoscout_copy" in result["message"]
    assert_no_local_path(result, tmp_path)


def test_stage_zero_without_any_binary_names_no_class(tmp_path: Path, places: dict[str, Path]) -> None:
    result = stage_zero()

    assert (result["status"], result["reason_code"]) == ("unknown", OPENCODE_CLI_MISSING)
    assert "binary" not in result["detail"]["opencode_cli"]
    assert_no_local_path(result, tmp_path)

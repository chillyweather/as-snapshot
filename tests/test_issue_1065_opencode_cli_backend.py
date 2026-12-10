"""Issue #1065: the ``opencode-cli`` backend, which runs description adjudication with web search.

Every call here runs a fake ``opencode``: a small Python script written into
the test's directory, which records what it was given and prints the events
a scenario names.  The real OpenCode program is never started and nothing
reaches the network.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from autoscout import codex_model_pin
from autoscout import model_client as client_module
from autoscout.codex_model_pin import CODEX_CLI_BACKEND
from autoscout.codex_model_pin import OPENCODE_CLI_BACKEND
from autoscout.codex_model_pin import CodexModelPin
from autoscout.codex_model_pin import ModelPinError
from autoscout.codex_model_pin import adjudication_model_pin
from autoscout.codex_model_pin import parse_model_pin
from autoscout.description_adjudication import SEARCH_DEPTH_DEEP
from autoscout.description_adjudication import SEARCH_DEPTH_FIELD
from autoscout.description_adjudication import CodexAdjudicationExitError
from autoscout.description_adjudication import CodexAdjudicationResponseError
from autoscout.description_adjudication import CodexDescriptionAdjudicationAdapter
from autoscout.model_client import OPENCODE_CLI_MAX_WEB_SEARCHES
from autoscout.model_client import OPENCODE_CLI_WEB_SEARCH_BUDGET
from autoscout.model_client import ModelCallResult
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelFailure
from autoscout.model_client import ModelRequest
from autoscout.model_client import ModelUsage
from autoscout.model_client import OpenCodeCliClient
from autoscout.model_client import first_json_object
from autoscout.model_client import model_client
from autoscout.model_client import opencode_cli_config
from autoscout.model_client import opencode_cli_failure
from autoscout.model_client import recording_model_usage
from autoscout.toolchain_preflight import EXA_KEY_UNUSABLE
from autoscout.toolchain_preflight import MODEL_TOOLCHAIN_HEALTHY
from autoscout.toolchain_preflight import OPENCODE_CLI_MISSING
from autoscout.toolchain_preflight import OPENCODE_CLI_VERSION_UNVERIFIED
from autoscout.toolchain_preflight import probe_codex_toolchain

SENTINEL_KEY = "exa-sentinel-key-0123456789"
ANSWER = {"resolved": True, "identity_key": "a work|an author"}

FAKE_OPENCODE = """#!{python}
import json, os, subprocess, sys, time
from pathlib import Path

here = Path(__file__).parent
scenario_file = here / "scenario.json"
scenario = json.loads(scenario_file.read_text()) if scenario_file.exists() else {{}}
if sys.argv[1:] == ["--version"]:
    (here / "version-calls").open("a").write("x")
    print("opencode v" + scenario.get("version", "2.4.2"))
    sys.exit(0)
record = {{
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "exa_key": os.environ.get("EXA_API_KEY"),
    "pwd": os.environ.get("PWD"),
    "config_content": os.environ.get("OPENCODE_CONFIG_CONTENT"),
    "env": dict(os.environ),
    "config": (Path.cwd() / "opencode.jsonc").read_text(),
    "stdin": sys.stdin.read(),
}}
(here / "record.json").write_text(json.dumps(record))
if scenario.get("grandchild"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    (here / "grandchild.pid").write_text(str(child.pid))
for event in scenario.get("events", []):
    print(json.dumps(event), flush=True)
sys.stderr.write(scenario.get("stderr", ""))
sys.stderr.flush()
time.sleep(scenario.get("sleep", 0))
sys.exit(scenario.get("exit", 0))
"""


def text_event(text: str, message: str = "msg-2") -> dict[str, Any]:
    return {"type": "text", "part": {"messageID": message, "text": text}}


REFUSED = 'No tool named "shell" is currently available. Please use a tool from the available tool list.'


def tool_event(tool: str, call: str, status: str = "completed", error: str = "cancelled") -> dict[str, Any]:
    """A ``tool_use`` event as OpenCode 2.4.2 prints it: once, when the call completed or failed."""
    state: dict[str, Any] = {"status": status, "input": {"query": "q"}, "metadata": {}}
    if status == "error":
        state["error"] = error
    return {
        "type": "tool_use",
        "timestamp": 1795708667888,
        "sessionID": "ses_test",
        "part": {
            "partID": f"prt_{call}",
            "sessionID": "ses_test",
            "messageID": "msg-1",
            "type": "tool",
            "id": call,
            "tool": tool,
            "state": state,
        },
    }


def step_event(tokens_in: int, tokens_out: int, reasoning: int = 0, cost: float = 0.01) -> dict[str, Any]:
    return {
        "type": "step_finish",
        "part": {
            "tokens": {
                "input": tokens_in,
                "output": tokens_out,
                "reasoning": reasoning,
                "cache": {"read": 5, "write": 1},
            },
            "cost": cost,
        },
    }


@pytest.fixture
def fake(tmp_path: Path) -> Path:
    """A fake ``opencode`` binary in its own directory; returns the directory."""
    home = tmp_path / "fake-opencode"
    home.mkdir()
    binary = home / "opencode"
    binary.write_text(FAKE_OPENCODE.format(python=sys.executable), encoding="utf-8")
    binary.chmod(0o755)
    return home


@pytest.fixture
def exa_key(tmp_path: Path) -> Path:
    key_file = tmp_path / "exa.env"
    key_file.write_text(f"EXA_API_KEY={SENTINEL_KEY}\n", encoding="utf-8")
    key_file.chmod(0o600)
    return key_file


def scenario(fake: Path, **values: Any) -> None:
    (fake / "scenario.json").write_text(json.dumps(values), encoding="utf-8")


def recorded(fake: Path) -> dict[str, Any]:
    result: dict[str, Any] = json.loads((fake / "record.json").read_text(encoding="utf-8"))
    return result


def request(tmp_path: Path, **overrides: Any) -> ModelRequest:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    (work / "work_item.json").write_text('[{"identity_key": "a work|an author"}]', encoding="utf-8")
    (work / "schema.json").write_text('{"type": "object"}', encoding="utf-8")
    values: dict[str, Any] = {
        "prompt": "Read work_item.json and adjudicate.",
        "response_path": work / "response.json",
        "model": "deepseek-v4.1-flash",
        "reasoning_effort": "high",
        "working_dir": work,
        "output_schema_path": work / "schema.json",
        "web_search": True,
        "isolated": True,
        "input_files": ("work_item.json",),
        "purpose": "description_adjudication",
    }
    values.update(overrides)
    return ModelRequest(**values)


def client(fake: Path, exa_key: Path) -> OpenCodeCliClient:
    return OpenCodeCliClient(binary=fake / "opencode", exa_key_file=exa_key)


# -- The command, the config and the environment -----------------------------------


def test_the_command_names_the_model_with_its_effort_and_carries_no_key(
    tmp_path: Path, fake: Path, exa_key: Path
) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.ANSWERED
    argv = recorded(fake)["argv"]
    assert argv[:9] == [
        "run",
        "--standalone",
        "--archived",
        "--format",
        "json",
        "--agent",
        "build",
        "-m",
        "opencode-go/deepseek-v4.1-flash#high",
    ]
    assert len(argv) == 10
    assert not any(SENTINEL_KEY in argument for argument in argv)
    assert recorded(fake)["stdin"] == ""


def test_the_message_embeds_the_input_file_and_the_schema(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    client(fake, exa_key).run(request(tmp_path), timeout=30)

    message = recorded(fake)["argv"][-1]
    assert '<file name="work_item.json">\n[{"identity_key": "a work|an author"}]\n</file>' in message
    assert message.index("</file>") < message.index("Read work_item.json and adjudicate.")
    assert message.endswith(
        'Answer with one JSON object only, no other text, matching this JSON schema:\n{"type": "object"}'
    )


def test_the_exa_key_reaches_the_child_environment_and_the_call_runs_in_the_working_directory(
    tmp_path: Path, fake: Path, exa_key: Path
) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert recorded(fake)["exa_key"] == SENTINEL_KEY
    assert Path(recorded(fake)["cwd"]) == tmp_path / "work"


def test_the_written_config_is_the_one_the_backend_builds(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert json.loads(recorded(fake)["config"]) == opencode_cli_config(web_search=True)


def test_pwd_and_the_config_content_reach_the_child_so_opencode_cannot_ignore_the_config(
    tmp_path: Path, fake: Path, exa_key: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The caller's own PWD is what OpenCode used to read, and it named another directory.
    monkeypatch.setenv("PWD", str(tmp_path))
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    client(fake, exa_key).run(request(tmp_path), timeout=30)

    record = recorded(fake)
    assert record["pwd"] == str(tmp_path / "work") == record["cwd"]
    assert json.loads(record["config_content"]) == json.loads(record["config"])
    assert json.loads(record["config_content"]) == opencode_cli_config(web_search=True)


def test_without_web_search_the_config_content_denies_everything(tmp_path: Path, fake: Path) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    OpenCodeCliClient(binary=fake / "opencode").run(request(tmp_path, web_search=False), timeout=30)

    assert json.loads(recorded(fake)["config_content"]) == opencode_cli_config(web_search=False)


@pytest.mark.parametrize("tool", ["shell", "read", "glob", "execute", "edit", "webfetch"])
def test_a_tool_outside_the_allowed_ones_stops_the_call_at_once(
    tmp_path: Path, fake: Path, exa_key: Path, tool: str
) -> None:
    scenario(fake, events=[tool_event("websearch", "s1"), tool_event(tool, "t1")], grandchild=True, sleep=60)
    started = time.monotonic()

    result = client(fake, exa_key).run(request(tmp_path), timeout=60)

    assert time.monotonic() - started < 20
    assert (result.status, result.failure) == (ModelCallStatus.EXIT_NONZERO, ModelFailure.TOOL_NOT_ALLOWED)
    assert repr(tool) in result.stderr
    grandchild = int((fake / "grandchild.pid").read_text())
    deadline = time.monotonic() + 5
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(grandchild)


def test_without_web_search_even_a_web_search_is_not_allowed(tmp_path: Path, fake: Path) -> None:
    scenario(fake, events=[tool_event("websearch", "s1"), text_event(json.dumps(ANSWER))])

    result = OpenCodeCliClient(binary=fake / "opencode").run(request(tmp_path, web_search=False), timeout=30)

    assert result.failure is ModelFailure.TOOL_NOT_ALLOWED


def test_only_completed_calls_are_counted_but_every_attempt_counts_toward_the_cap(
    tmp_path: Path, fake: Path, exa_key: Path
) -> None:
    scenario(
        fake,
        events=[
            tool_event("websearch", "s1", status="error"),
            tool_event("websearch", "s2"),
            text_event(json.dumps(ANSWER)),
        ],
    )

    with recording_model_usage() as ledger:
        result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.ANSWERED
    entry = ledger.drain()[0]
    assert entry["web_searches"] == 1
    assert "web_fetches" not in entry

    attempts = OPENCODE_CLI_MAX_WEB_SEARCHES + 1
    scenario(fake, events=[tool_event("websearch", f"c{index}", status="error") for index in range(attempts)], sleep=60)
    capped = client(fake, exa_key).run(request(tmp_path), timeout=60)
    assert capped.failure is ModelFailure.TOOL_CAP_EXCEEDED
    assert capped.usage is not None and capped.usage.web_searches == 0


def test_the_child_gets_an_empty_config_home_and_project_configs_off(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    client(fake, exa_key).run(request(tmp_path), timeout=30)

    env = recorded(fake)["env"]
    config_home = tmp_path / "work" / "opencode-config-home"
    assert env["XDG_CONFIG_HOME"] == str(config_home)
    assert env["OPENCODE_CONFIG_DIR"] == str(config_home / "opencode")
    assert env["OPENCODE_DISABLE_PROJECT_CONFIG"] == "1"
    assert env["OPENCODE_DISABLE_CLAUDE_CODE"] == "1"
    assert env["OPENCODE_DISABLE_AUTOUPDATE"] == "1"


def test_the_child_environment_is_an_allowlist(
    tmp_path: Path, fake: Path, exa_key: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUTOSCOUT_NOTIFY_SMTP_PASSWORD", "smtp-sentinel")
    monkeypatch.setenv("OPENCODE_API_KEY", "go-sentinel")
    monkeypatch.setenv("OPENCODE_CONFIG", "/somewhere/else.json")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/operator/config")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    client(fake, exa_key).run(request(tmp_path), timeout=30)

    env = recorded(fake)["env"]
    assert "AUTOSCOUT_NOTIFY_SMTP_PASSWORD" not in env
    assert "OPENCODE_API_KEY" not in env
    assert "OPENCODE_CONFIG" not in env
    assert env["XDG_CONFIG_HOME"] != "/operator/config"
    # The login lives in the data directory, which the child keeps.
    assert env["XDG_DATA_HOME"] == str(tmp_path / "data")
    assert (env["HOME"], env["PATH"], env["LANG"]) == (os.environ["HOME"], os.environ["PATH"], "C.UTF-8")
    allowed = {"PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR", "PWD", "EXA_API_KEY", "OPENCODE_CONFIG_CONTENT"}
    allowed |= {
        "OPENCODE_CONFIG_DIR",
        "OPENCODE_DISABLE_PROJECT_CONFIG",
        "OPENCODE_DISABLE_CLAUDE_CODE",
        "OPENCODE_DISABLE_AUTOUPDATE",
    }
    allowed |= {"HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "NO_PROXY", "no_proxy"}
    # The interpreter of the fake itself may add LC_CTYPE; nothing else appears.
    extra = {name for name in env if name not in allowed and not name.startswith("XDG_")} - {"LC_CTYPE"}
    assert extra == set()


def test_the_rules_are_repeated_under_the_agent_the_call_runs() -> None:
    config = opencode_cli_config(web_search=True)

    assert config["agents"] == {"build": {"permissions": config["permissions"]}}
    assert opencode_cli_config(web_search=False)["agents"]["build"]["permissions"] == [
        {"action": "*", "resource": "*", "effect": "deny"}
    ]


def _rules(config: dict[str, Any], action: str) -> list[tuple[str, str]]:
    return [(rule["resource"], rule["effect"]) for rule in config["permissions"] if rule["action"] in (action, "*")]


def _glob(pattern: str, value: str) -> bool:
    """OpenCode's whole-value wildcards: ``*`` any run, ``?`` one character, nothing else special."""
    expression = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(expression, value, re.DOTALL) is not None


def _effect(config: dict[str, Any], action: str, resource: str) -> str:
    """The last matching rule wins; no match asks, which a run without a client cannot answer."""
    effect = "ask"
    for pattern, rule_effect in _rules(config, action):
        if _glob(pattern, resource):
            effect = rule_effect
    return effect


def test_without_web_search_the_config_denies_everything() -> None:
    config = opencode_cli_config(web_search=False)

    assert config["permissions"] == [{"action": "*", "resource": "*", "effect": "deny"}]
    assert _effect(config, "webfetch", "https://example.com/") == "deny"
    assert _effect(config, "websearch", "a query") == "deny"


def test_with_web_search_only_web_search_is_allowed() -> None:
    config = opencode_cli_config(web_search=True)

    assert config["permissions"] == [
        {"action": "*", "resource": "*", "effect": "deny"},
        {"action": "websearch", "resource": "*", "effect": "allow"},
    ]
    assert config["websearch"] == {"provider": "exa"}
    assert _effect(config, "websearch", "a book by an author") == "allow"
    # No tool the model has takes a URL: OpenCode forces loopback into NO_PROXY,
    # so a fetch could reach the server's own services past the proxy.
    for url in ("https://www.penguin.co.uk/books/1/a-work", "http://LocalHost:8899/health"):
        assert _effect(config, "webfetch", url) == "deny"
    for action in ("read", "edit", "shell", "glob", "grep", "external_directory", "subagent", "execute"):
        assert _effect(config, action, "/etc/passwd") == "deny"


# -- The answer --------------------------------------------------------------------


def test_the_answer_skips_a_leading_sentence(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(
        fake,
        events=[
            text_event("I'll start by searching.", message="msg-1"),
            text_event("I'll start by reading the work item file. " + json.dumps(ANSWER)),
        ],
    )
    work = request(tmp_path)

    result = client(fake, exa_key).run(work, timeout=30)

    assert result.status is ModelCallStatus.ANSWERED
    assert result.payload == ANSWER
    assert json.loads(work.response_path.read_text(encoding="utf-8")) == ANSWER


def test_the_answer_is_read_from_a_code_fence(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(fake, events=[text_event("Here it is:\n```json\n" + json.dumps(ANSWER, indent=2) + "\n```\n")])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert (result.status, result.payload) == (ModelCallStatus.ANSWERED, ANSWER)


def test_an_answer_without_a_json_object_is_unreadable(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(fake, events=[text_event("I could not find anything about this book.")])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.UNREADABLE_RESPONSE
    assert not (tmp_path / "work" / "response.json").exists()


def test_first_json_object_skips_braces_that_are_not_an_object() -> None:
    assert first_json_object('{not json} then {"a": [1, {"b": 2}]} and {"c": 3}') == {"a": [1, {"b": 2}]}
    assert first_json_object("[1, 2]") is None


# -- Bounds ------------------------------------------------------------------------


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed child of an exited parent may linger as a zombie until it is reaped.
    try:
        status = Path(f"/proc/{pid}/stat").read_text().split()[2]
    except OSError:
        return False
    return status != "Z"


def test_the_timeout_kills_the_whole_process_group(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(fake, grandchild=True, sleep=60)
    started = time.monotonic()

    result = client(fake, exa_key).run(request(tmp_path), timeout=1.5)

    assert result.status is ModelCallStatus.TIMEOUT
    assert time.monotonic() - started < 20
    grandchild = int((fake / "grandchild.pid").read_text())
    deadline = time.monotonic() + 5
    while _alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(grandchild)


def test_the_web_search_cap_stops_the_call(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    searches = OPENCODE_CLI_MAX_WEB_SEARCHES + 1
    scenario(fake, events=[tool_event("websearch", f"call-{index}") for index in range(searches)], sleep=60)
    started = time.monotonic()

    result = client(fake, exa_key).run(request(tmp_path), timeout=60)

    assert time.monotonic() - started < 20
    assert result.status is ModelCallStatus.EXIT_NONZERO
    assert result.failure is ModelFailure.TOOL_CAP_EXCEEDED
    assert f"{OPENCODE_CLI_MAX_WEB_SEARCHES} web searches" in result.stderr


def test_searches_up_to_the_cap_are_allowed(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    searches = [tool_event("websearch", f"call-{index}") for index in range(OPENCODE_CLI_MAX_WEB_SEARCHES)]
    scenario(fake, events=[*searches, text_event(json.dumps(ANSWER))])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.ANSWERED
    assert result.usage is not None and result.usage.web_searches == OPENCODE_CLI_MAX_WEB_SEARCHES


def test_the_prompted_search_budget_stays_below_the_hard_stop() -> None:
    # The cap is a backstop: a model that keeps to its budget is never stopped by it.
    assert 0 < OPENCODE_CLI_WEB_SEARCH_BUDGET < OPENCODE_CLI_MAX_WEB_SEARCHES


def test_a_tool_call_reported_twice_counts_once(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    repeated = [tool_event("websearch", "same-call") for _ in range(10)]
    scenario(fake, events=[*repeated, text_event(json.dumps(ANSWER))])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.ANSWERED
    assert result.usage is not None and result.usage.web_searches == 1


def test_usage_is_summed_and_the_searches_are_recorded(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(
        fake,
        events=[
            tool_event("websearch", "s1"),
            step_event(1000, 200, reasoning=50, cost=0.01),
            tool_event("websearch", "s2"),
            step_event(3000, 400, cost=0.02),
            text_event(json.dumps(ANSWER)),
        ],
    )

    with recording_model_usage() as ledger:
        result = client(fake, exa_key).run(request(tmp_path, subject="a work|an author"), timeout=30)

    assert result.status is ModelCallStatus.ANSWERED
    assert ledger.drain() == [
        {
            "purpose": "description_adjudication",
            "backend": "opencode-cli",
            "model": "deepseek-v4.1-flash",
            "subject": "a work|an author",
            "input": 4000,
            "output": 650,
            "cache_read_input": 10,
            "cache_creation_input": 2,
            "list_cost_usd": 0.03,
            "web_searches": 2,
        }
    ]
    assert ledger.totals()["web_searches"] == 2


def test_other_backends_record_no_tool_counts() -> None:
    record = ModelUsage(10, 20).as_record()

    assert "web_searches" not in record


# -- Failures ----------------------------------------------------------------------


def test_a_missing_binary_does_not_start(tmp_path: Path, exa_key: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "OPENCODE_CLI_NAME", "autoscout-no-such-opencode")
    monkeypatch.setattr(client_module, "OPENCODE_CLI_FALLBACK", tmp_path / "nowhere" / "opencode")

    result = OpenCodeCliClient(exa_key_file=exa_key).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.NOT_STARTED
    assert isinstance(result.spawn_error, FileNotFoundError)


def test_the_installer_location_is_the_fallback(tmp_path: Path, fake: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "OPENCODE_CLI_NAME", "autoscout-no-such-opencode")
    monkeypatch.setattr(client_module, "OPENCODE_CLI_FALLBACK", fake / "opencode")

    assert client_module.opencode_cli_binary() == str(fake / "opencode")


@pytest.mark.parametrize("content", [None, "OTHER=1\n", "EXA_API_KEY=bad key with spaces\n"])
def test_an_unusable_key_file_fails_the_call_before_opencode_starts(
    tmp_path: Path, fake: Path, content: str | None
) -> None:
    key_file = tmp_path / "exa.env"
    if content is not None:
        key_file.write_text(content, encoding="utf-8")
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    result = OpenCodeCliClient(binary=fake / "opencode", exa_key_file=key_file).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.NOT_STARTED
    assert result.failure is ModelFailure.SEARCH_KEY_MISSING
    assert "~/.config/autoscout/exa.env" in result.stderr
    assert not (fake / "record.json").exists()


def test_a_call_without_web_search_needs_no_key(tmp_path: Path, fake: Path) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    result = OpenCodeCliClient(binary=fake / "opencode", exa_key_file=tmp_path / "missing.env").run(
        request(tmp_path, web_search=False), timeout=30
    )

    assert result.status is ModelCallStatus.ANSWERED
    assert recorded(fake)["exa_key"] is None


def test_a_non_zero_exit_without_a_known_cause_is_reported_with_a_scrubbed_excerpt(
    tmp_path: Path, fake: Path, exa_key: Path
) -> None:
    scenario(fake, stderr=f"something broke near {SENTINEL_KEY}\n", exit=3)

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert (result.status, result.returncode, result.failure) == (ModelCallStatus.EXIT_NONZERO, 3, ModelFailure.NONE)
    assert "something broke" in result.stderr
    assert SENTINEL_KEY not in result.stderr


@pytest.mark.parametrize(
    ("error", "stderr", "failure"),
    [
        (
            {"type": "provider.go-limit", "message": "OpenCode Go weekly usage limit reached."},
            "",
            ModelFailure.USAGE_LIMIT,
        ),
        (
            {"type": "provider.no-route", "message": "Model unavailable: opencode-go/x"},
            "",
            ModelFailure.MODEL_UNAVAILABLE,
        ),
        ({"type": "provider.auth", "message": "not logged in"}, "", ModelFailure.KEY_REJECTED),
        (None, "Error: You've hit your usage limit.", ModelFailure.USAGE_LIMIT),
    ],
)
def test_failures_map_to_the_kinds_the_stages_handle(
    tmp_path: Path, fake: Path, exa_key: Path, error: dict[str, str] | None, stderr: str, failure: ModelFailure
) -> None:
    events = [{"type": "error", "error": error}] if error is not None else []
    scenario(fake, events=events, stderr=stderr, exit=1)

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.EXIT_NONZERO
    assert result.failure is failure


def test_an_error_event_without_an_answer_is_a_failure_even_on_exit_zero(
    tmp_path: Path, fake: Path, exa_key: Path
) -> None:
    scenario(fake, events=[{"type": "error", "error": {"type": "provider.quota", "message": "Quota exhausted"}}])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert (result.status, result.failure) == (ModelCallStatus.EXIT_NONZERO, ModelFailure.USAGE_LIMIT)


def test_failure_wording_alone_is_classified() -> None:
    assert opencode_cli_failure([], "Model unavailable: opencode-go/x") is ModelFailure.MODEL_UNAVAILABLE
    assert opencode_cli_failure([], "OpenCode Go usage limit reached") is ModelFailure.USAGE_LIMIT
    assert opencode_cli_failure(["provider.internal"], "") is ModelFailure.SERVICE_ERROR
    assert opencode_cli_failure([], "") is ModelFailure.NONE


def test_model_client_returns_the_opencode_cli_client() -> None:
    assert isinstance(model_client("opencode-cli"), OpenCodeCliClient)


# -- The pin -----------------------------------------------------------------------

ENTRY = {"model": "gpt-pinned", "reasoning_effort": "medium"}
CLI_ENTRY = {"model": "deepseek-v4.1-flash", "reasoning_effort": "high", "backend": "opencode-cli"}
GO_ENTRY = {"model": "deepseek-v4.1-flash", "reasoning_effort": "high", "backend": "opencode-go"}


def test_adjudication_may_run_on_the_opencode_cli() -> None:
    pin = adjudication_model_pin({"extraction": GO_ENTRY, "description": GO_ENTRY, "adjudication": CLI_ENTRY})

    assert (pin.backend, pin.model, pin.reasoning_effort) == ("opencode-cli", "deepseek-v4.1-flash", "high")


@pytest.mark.parametrize("key", ["extraction", "description"])
def test_extraction_and_description_may_not_run_on_the_opencode_cli(key: str) -> None:
    with pytest.raises(ModelPinError, match="may not be on 'opencode-cli'"):
        parse_model_pin({"extraction": ENTRY, "description": ENTRY, key: CLI_ENTRY}, key=key)


def test_a_top_level_opencode_cli_backend_is_refused_for_extraction() -> None:
    with pytest.raises(ModelPinError, match="opencode-cli"):
        parse_model_pin({"backend": "opencode-cli", "extraction": ENTRY})


def test_adjudication_on_a_backend_without_web_search_is_still_refused() -> None:
    with pytest.raises(ModelPinError, match="must be on 'codex-cli' or 'opencode-cli'"):
        adjudication_model_pin({"description": GO_ENTRY, "adjudication": GO_ENTRY})


# -- The adjudication adapter -----------------------------------------------------


@pytest.fixture
def cli_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pin_file = tmp_path / "codex-model-pin.json"
    pin_file.write_text(
        json.dumps({"extraction": GO_ENTRY, "description": GO_ENTRY, "adjudication": CLI_ENTRY}), encoding="utf-8"
    )
    monkeypatch.setattr(codex_model_pin, "DEFAULT_PIN_PATH", pin_file)
    return pin_file


def test_the_adapter_runs_on_the_client_the_adjudication_pin_names(cli_pin: Path) -> None:
    adapter = CodexDescriptionAdjudicationAdapter()

    assert isinstance(adapter._client, OpenCodeCliClient)
    assert (adapter._model, adapter._reasoning_effort) == ("deepseek-v4.1-flash", "high")


class _RecordingClient:
    def __init__(self, result: ModelCallResult, backend: str = "") -> None:
        self.result = result
        self.backend = backend
        self.requests: list[ModelRequest] = []

    def run(self, request: ModelRequest, *, timeout: float, runner: Any = None) -> ModelCallResult:
        self.requests.append(request)
        return self.result


def test_the_adapter_sends_the_work_item_as_an_input_file(cli_pin: Path) -> None:
    fake_client = _RecordingClient(ModelCallResult(ModelCallStatus.EXIT_NONZERO, 1))
    adapter = CodexDescriptionAdjudicationAdapter(client=fake_client)  # type: ignore[arg-type]

    with pytest.raises(CodexAdjudicationExitError):
        adapter.adjudicate({"identity_key": "a work|an author", "title": "A Work"})

    sent = fake_client.requests[0]
    assert sent.input_files == ("work_item.json",)
    assert sent.web_search is True
    assert sent.model == "deepseek-v4.1-flash"


# The adjudication prompt exactly as the Codex CLI received it before #1065
# gave the OpenCode CLI a search budget, first call and deeper call. A
# deliberate tripwire: the Codex prompt must not change with that budget.
CODEX_PROMPT_SHA256 = {
    False: "c6030791b67d6f8579343127e459f83f55b689d5b33591ab3b2acfce260751f8",
    True: "88ec8c70b69ba08554ba53476e8d903988d0f5c5d5a2269dc45e1935223c15d0",
}


def _sent_prompt(backend: str, *, deep: bool) -> str:
    fake_client = _RecordingClient(ModelCallResult(ModelCallStatus.EXIT_NONZERO, 1), backend=backend)
    adapter = CodexDescriptionAdjudicationAdapter(client=fake_client)  # type: ignore[arg-type]
    item: dict[str, Any] = {"identity_key": "a work|an author", "title": "A Work"}
    if deep:
        item[SEARCH_DEPTH_FIELD] = SEARCH_DEPTH_DEEP
    with pytest.raises(CodexAdjudicationExitError):
        adapter.adjudicate(item)
    return fake_client.requests[0].prompt


@pytest.mark.parametrize("deep", [False, True])
def test_the_codex_cli_prompt_names_no_search_budget_and_is_unchanged(cli_pin: Path, deep: bool) -> None:
    prompt = _sent_prompt(CODEX_CLI_BACKEND, deep=deep)

    assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == CODEX_PROMPT_SHA256[deep]


@pytest.mark.parametrize("deep", [False, True])
def test_the_opencode_cli_prompt_states_the_search_budget(cli_pin: Path, deep: bool) -> None:
    prompt = _sent_prompt(OPENCODE_CLI_BACKEND, deep=deep)

    assert prompt.startswith(_sent_prompt(CODEX_CLI_BACKEND, deep=deep))
    assert f"at most {OPENCODE_CLI_WEB_SEARCH_BUDGET} web searches" in prompt
    assert "set resolved to false with a concrete unresolved_reason" in prompt


def test_the_adapter_names_the_book_in_the_usage_ledger(cli_pin: Path) -> None:
    fake_client = _RecordingClient(ModelCallResult(ModelCallStatus.EXIT_NONZERO, 1), backend=OPENCODE_CLI_BACKEND)
    adapter = CodexDescriptionAdjudicationAdapter(client=fake_client)  # type: ignore[arg-type]

    with pytest.raises(CodexAdjudicationExitError):
        adapter.adjudicate({"identity_key": " a work|an author ", "title": "A Work"})

    assert fake_client.requests[0].subject == "a work|an author"


@pytest.mark.parametrize(
    ("result", "detail"),
    [
        (
            ModelCallResult(ModelCallStatus.EXIT_NONZERO, 1, failure=ModelFailure.USAGE_LIMIT),
            "usage limit (exit code 1)",
        ),
        (
            ModelCallResult(ModelCallStatus.EXIT_NONZERO, -9, failure=ModelFailure.TOOL_CAP_EXCEEDED),
            "exit code -9 (tool_cap_exceeded)",
        ),
        (ModelCallResult(ModelCallStatus.EXIT_NONZERO, 7), "exit code 7"),
        (
            ModelCallResult(ModelCallStatus.NOT_STARTED, failure=ModelFailure.SEARCH_KEY_MISSING),
            "not started (search_key_missing)",
        ),
    ],
)
def test_the_adapter_names_why_a_call_failed(cli_pin: Path, result: ModelCallResult, detail: str) -> None:
    adapter = CodexDescriptionAdjudicationAdapter(client=_RecordingClient(result))  # type: ignore[arg-type]

    with pytest.raises(CodexAdjudicationExitError) as raised:
        adapter.adjudicate({"identity_key": "a work|an author", "title": "A Work"})
    assert str(raised.value) == detail


def test_the_adapter_runs_the_fake_opencode_end_to_end(
    cli_pin: Path, fake: Path, exa_key: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_module, "OPENCODE_CLI_NAME", str(fake / "opencode"))
    monkeypatch.setattr(client_module, "EXA_KEY_FILE", exa_key)
    scenario(fake, events=[text_event('Done. {"resolved": "not a schema-valid answer"}')])

    with pytest.raises(CodexAdjudicationResponseError, match="schema invalid"):
        CodexDescriptionAdjudicationAdapter().adjudicate({"identity_key": "a work|an author", "title": "A Work"})

    message = recorded(fake)["argv"][-1]
    assert '<file name="work_item.json">' in message
    assert "a work|an author" in message
    assert "matching this JSON schema" in message


# -- Stage 0 -----------------------------------------------------------------------

GO_PIN = CodexModelPin("deepseek-v4.1-flash", "high", "test", backend="opencode-go")
CLI_PIN = CodexModelPin("deepseek-v4.1-flash", "high", "test", backend="opencode-cli")
CODEX_PIN = CodexModelPin("gpt-pinned", "medium", "test")


def _no_codex(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("Stage 0 must not touch Codex here")


def _stage_zero(**kwargs: Any) -> dict[str, Any]:
    from autoscout.model_client import CatalogLookup

    listed = CatalogLookup(readable=True, listed=True, efforts=("high",), training=False)
    defaults: dict[str, Any] = {
        "codex_version_fn": _no_codex,
        "features_fn": _no_codex,
        "global_model_fn": _no_codex,
        "exec_fn": _no_codex,
        "description_exec_fn": _no_codex,
        "pin_fn": lambda: GO_PIN,
        "description_pin_fn": lambda: GO_PIN,
        "adjudication_pin_fn": lambda: CLI_PIN,
        "opencode_catalog_fn": lambda _pin, **_kwargs: listed,
        "opencode_probe_fn": lambda _pin: ModelCallResult(ModelCallStatus.ANSWERED, payload={"ok": True}),
        "opencode_cli_version_fn": lambda: ("opencode v2.4.2", ""),
        "exa_key_fn": lambda: (SENTINEL_KEY, ""),
    }
    defaults.update(kwargs)
    return probe_codex_toolchain(**defaults)


def test_stage_zero_needs_no_codex_when_no_pin_runs_on_it() -> None:
    result = _stage_zero()

    assert (result["status"], result["reason_code"]) == ("pass", MODEL_TOOLCHAIN_HEALTHY)
    assert result["detail"]["opencode_cli"] == {
        "role": "adjudication",
        "backend": "opencode-cli",
        "model": "deepseek-v4.1-flash",
        "cli_version": "opencode v2.4.2",
        "check": "ready",
    }
    assert result["detail"]["adjudication_model_pin"]["backend"] == "opencode-cli"
    assert SENTINEL_KEY not in json.dumps(result)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"opencode_cli_version_fn": lambda: ("", "the opencode CLI is not on PATH")}, OPENCODE_CLI_MISSING),
        ({"exa_key_fn": lambda: (None, "~/.config/autoscout/exa.env is missing")}, EXA_KEY_UNUSABLE),
        ({"opencode_cli_version_fn": lambda: ("opencode v2.5.0", "")}, OPENCODE_CLI_VERSION_UNVERIFIED),
    ],
)
def test_stage_zero_reports_a_missing_cli_or_key_as_unknown_not_fail(overrides: dict[str, Any], reason: str) -> None:
    result = _stage_zero(**overrides)

    # ``unknown`` never stops the weekly run; only ``fail`` does.
    assert (result["status"], result["reason_code"]) == ("unknown", reason)
    assert "only adjudication fails" in result["message"]


def test_stage_zero_still_checks_codex_for_the_pins_on_it() -> None:
    calls: list[str] = []

    def version() -> tuple[str, str]:
        calls.append("version")
        return "codex-cli 0.167.0", ""

    result = _stage_zero(
        pin_fn=lambda: CODEX_PIN,
        codex_version_fn=version,
        features_fn=lambda _flags: (0, "memories  stable  false\n", ""),
        global_model_fn=lambda: "gpt-5.5",
        exec_fn=lambda: (0, "OK", "model: gpt-pinned\nreasoning effort: medium\n"),
        exa_key_fn=lambda: (None, "~/.config/autoscout/exa.env is missing"),
    )

    assert calls == ["version"]
    # The Codex checks passed; the adjudication problem stays visible.
    assert (result["status"], result["reason_code"]) == ("unknown", EXA_KEY_UNUSABLE)
    assert result["detail"]["opencode_cli"]["check"] == EXA_KEY_UNUSABLE


# -- Round 2: the egress proxy, the guard and the patterns ------------------------


def test_the_child_environment_carries_the_proxy(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    client(fake, exa_key).run(request(tmp_path), timeout=30)

    env = recorded(fake)["env"]
    proxy = env["HTTPS_PROXY"]
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+", proxy)
    assert env["HTTP_PROXY"] == env["https_proxy"] == env["http_proxy"] == proxy
    assert env["NO_PROXY"] == env["no_proxy"] == ""


def test_a_proxy_that_cannot_start_fails_the_call_cleanly(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    from autoscout.egress_proxy import EgressProxy
    from autoscout.egress_proxy import EgressProxyError

    class Broken(EgressProxy):
        def start(self) -> EgressProxy:
            raise EgressProxyError("no port")

    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    result = OpenCodeCliClient(binary=fake / "opencode", exa_key_file=exa_key, proxy_factory=Broken).run(
        request(tmp_path), timeout=30
    )

    assert (result.status, result.failure) == (ModelCallStatus.NOT_STARTED, ModelFailure.EGRESS_PROXY_FAILED)
    assert not (fake / "record.json").exists()


@pytest.mark.parametrize(
    "message",
    [
        REFUSED,
        "Permission denied: shell",
        "Blocked by configuration policy",
        "Blocked by your organization's policy",
    ],
)
def test_a_disallowed_tool_opencode_refused_is_recorded_without_stopping_the_call(
    tmp_path: Path, fake: Path, exa_key: Path, message: str
) -> None:
    scenario(fake, events=[tool_event("shell", "t1", status="error", error=message), text_event(json.dumps(ANSWER))])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.status is ModelCallStatus.ANSWERED
    assert "refused tool shell" in result.stderr


@pytest.mark.parametrize(
    "message",
    [
        "cancelled",
        "Command failed with exit code 1: curl: (7) Failed to connect",
        "bash: /root: Permission denied",
        'Error: No tool named "x" was found in the output',
    ],
)
def test_a_disallowed_tool_that_ran_and_failed_stops_the_call(
    tmp_path: Path, fake: Path, exa_key: Path, message: str
) -> None:
    scenario(fake, events=[tool_event("shell", "t1", status="error", error=message), text_event(json.dumps(ANSWER))])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.failure is ModelFailure.TOOL_NOT_ALLOWED
    assert "'shell'" in result.stderr


def test_a_completed_disallowed_tool_still_stops_the_call(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(
        fake,
        events=[
            tool_event("shell", "t1", status="error", error=REFUSED),
            tool_event("read", "t2"),
            text_event(json.dumps(ANSWER)),
        ],
    )

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert result.failure is ModelFailure.TOOL_NOT_ALLOWED
    assert "'read'" in result.stderr


# -- Round 4: the verified version and the suite's own guard ----------------------


def test_an_unverified_opencode_version_is_refused_before_anything_runs(
    tmp_path: Path, fake: Path, exa_key: Path
) -> None:
    scenario(fake, version="2.5.0", events=[text_event(json.dumps(ANSWER))])

    result = client(fake, exa_key).run(request(tmp_path), timeout=30)

    assert (result.status, result.failure) == (ModelCallStatus.NOT_STARTED, ModelFailure.CLI_VERSION_UNVERIFIED)
    assert "2.5.0" in result.stderr
    assert not (fake / "record.json").exists()


def test_the_version_is_read_once_per_process(tmp_path: Path, fake: Path, exa_key: Path) -> None:
    scenario(fake, events=[text_event(json.dumps(ANSWER))])

    for _ in range(3):
        assert client(fake, exa_key).run(request(tmp_path), timeout=30).status is ModelCallStatus.ANSWERED

    assert (fake / "version-calls").read_text() == "x"


def test_version_numbers_are_read_from_the_cli_output() -> None:
    from autoscout.model_client import opencode_cli_version_number

    assert opencode_cli_version_number("opencode v2.4.2\n") == "2.4.2"
    assert opencode_cli_version_number("2.4.2") == "2.4.2"
    assert opencode_cli_version_number("opencode v2.4.2-beta.1") == "2.4.2-beta.1"
    assert opencode_cli_version_number("no version here") == ""


def test_the_suite_never_finds_the_real_opencode_or_exa_key() -> None:
    from autoscout.model_client import EXA_KEY_FILE
    from autoscout.model_client import opencode_cli_binary
    from autoscout.model_client import read_exa_key

    # The autouse guard in conftest.py hides both from every test.
    assert opencode_cli_binary() is None
    assert read_exa_key()[0] is None
    assert not Path(EXA_KEY_FILE).exists()


def test_a_title_with_a_filtered_word_keeps_its_subject_in_the_workflow_log() -> None:
    from autoscout.weekly_workflow import _sanitize_log_entry

    call = {"purpose": "description_adjudication", "subject": "the secret history|donna tartt", "web_searches": 5}
    assert _sanitize_log_entry({"stage": "adjudication", "model_calls": [call]})["model_calls"] == [call]


def test_other_values_with_a_filtered_word_are_still_dropped_from_the_workflow_log() -> None:
    from autoscout.weekly_workflow import _sanitize_log_entry

    assert "detail" not in _sanitize_log_entry({"detail": "bad api_key supplied"})

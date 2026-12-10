"""Issue #1065: an OpenCode Go backend for the model client.

OpenCode Go serves its models in the Claude API's message format, so the
Claude client sends to it.  No test here opens a socket or needs a key: every
request goes to the fake connection of the #1149 tests, and the key file is a
temporary file holding a sentinel value.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autoscout import model_client as model_client_module
from autoscout.codex_model_pin import CodexModelPin
from autoscout.codex_model_pin import ModelPinError
from autoscout.codex_model_pin import adjudication_model_pin
from autoscout.codex_model_pin import parse_model_pin
from autoscout.model_client import ClaudeApiClient
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelFailure
from autoscout.model_client import ModelRequest
from autoscout.model_client import OpenCodeGoClient
from autoscout.model_client import PriorExchange
from autoscout.model_client import model_client_for
from autoscout.model_client import recording_model_usage
from tests.test_issue_1149_claude_api_backend import FakeApi
from tests.test_issue_1149_claude_api_backend import FakeResponse
from tests.test_issue_1149_claude_api_backend import error

SENTINEL_KEY = "sk-opencode-sentinel-0123456789SECRET"
CLAUDE_KEY = "sk-ant-sentinel-0123456789abcdefSECRET"
MODEL = "deepseek-v4.1-flash"
ENTRY = {"model": "gpt-pinned", "reasoning_effort": "medium"}
GO_ENTRY = {"model": MODEL, "reasoning_effort": "high", "backend": "opencode-go"}
GO_USAGE = {
    "input_tokens": 85,
    "output_tokens": 39,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
    "cost": 0,
    "opencode": {
        "billing_source": "go",
        "list_cost": 0.00003615,
        "allowance": 0.00002169,
        "tokens": {"input": 85, "output": 39, "reasoning": 28},
    },
}
UNAVAILABLE = (
    "Model deepseek-nope isn't included in OpenCode Go. See the models it includes at https://opencode.ai/console/go."
)


def go_message(text: str, *, stop_reason: str = "end_turn", usage: dict[str, Any] | None = None) -> FakeResponse:
    """An answer as OpenCode Go gives it: a thinking block with an empty signature, then the text."""
    return FakeResponse(
        200,
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "content": [{"type": "thinking", "thinking": "Short.", "signature": ""}, {"type": "text", "text": text}],
            "stop_reason": stop_reason,
            "usage": GO_USAGE if usage is None else usage,
        },
    )


@pytest.fixture()
def key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "opencode.env"
    path.write_text(f"OPENCODE_API_KEY={SENTINEL_KEY}\n", encoding="utf-8")
    monkeypatch.setattr(model_client_module, "OPENCODE_KEY_FILE", path)
    claude = tmp_path / "claude.env"
    claude.write_text(f"ANTHROPIC_API_KEY={CLAUDE_KEY}\n", encoding="utf-8")
    monkeypatch.setattr(model_client_module, "CLAUDE_KEY_FILE", claude)
    return path


def _client(api: FakeApi, **kwargs: Any) -> OpenCodeGoClient:
    return OpenCodeGoClient(connection_factory=api, sleep=lambda _seconds: None, **kwargs)


def _request(tmp_path: Path, **kwargs: Any) -> ModelRequest:
    fields: dict[str, Any] = {
        "prompt": "Read items.json and answer.",
        "response_path": tmp_path / "response.json",
        "model": MODEL,
        "reasoning_effort": "high",
        "working_dir": tmp_path,
    }
    fields.update(kwargs)
    return ModelRequest(**fields)


# -- The pin -----------------------------------------------------------------------


def test_the_backend_is_accepted_at_the_top_level_and_per_entry() -> None:
    top = parse_model_pin({"backend": "opencode-go", "extraction": {"model": MODEL, "reasoning_effort": "high"}})
    entry = parse_model_pin({"extraction": ENTRY, "description": GO_ENTRY}, key="description")

    assert top == CodexModelPin(MODEL, "high", "", backend="opencode-go")
    assert entry == CodexModelPin(MODEL, "high", "", backend="opencode-go")
    assert isinstance(model_client_for(entry), OpenCodeGoClient)


@pytest.mark.parametrize("effort", ["low", "high", "max", "medium", "minimal"])
def test_an_opencode_pin_takes_any_shape_valid_effort(effort: str) -> None:
    assert parse_model_pin({"extraction": {**GO_ENTRY, "reasoning_effort": effort}}).reasoning_effort == effort


@pytest.mark.parametrize("effort", ["", "HIGH-1", "x" * 33])
def test_an_opencode_pin_still_refuses_a_malformed_effort(effort: str) -> None:
    with pytest.raises(ModelPinError):
        parse_model_pin({"extraction": {**GO_ENTRY, "reasoning_effort": effort}})


def test_adjudication_still_needs_a_codex_pin_when_the_description_pin_is_on_opencode() -> None:
    moved = {"extraction": ENTRY, "description": GO_ENTRY}

    with pytest.raises(ModelPinError, match="adjudication"):
        adjudication_model_pin(moved)
    with pytest.raises(ModelPinError, match="must be on"):
        adjudication_model_pin({**moved, "adjudication": GO_ENTRY})


# -- The request -------------------------------------------------------------------


def test_the_request_goes_to_opencode_go_with_every_header_and_the_key_in_one(tmp_path: Path, key_file: Path) -> None:
    (tmp_path / "items.json").write_text('[{"title": "A"}]', encoding="utf-8")
    api = FakeApi(go_message('{"ok": true}'))

    result = _client(api).run(_request(tmp_path, input_files=("items.json",)), timeout=60)

    assert result.status is ModelCallStatus.ANSWERED
    (sent,) = api.requests
    assert (sent["host"], sent["method"], sent["path"]) == (
        "opencode.ai",
        "POST",
        "/inference/go/anthropic/v1/messages",
    )
    headers = sent["headers"]
    assert headers["x-api-key"] == SENTINEL_KEY
    assert headers["content-type"] == "application/json"
    assert headers["anthropic-version"]
    assert headers["User-Agent"] == "autoscout/1.0"
    assert headers["x-opencode-session"].startswith("autoscout-")
    assert len(headers["x-opencode-session"]) == len("autoscout-") + 32
    assert [name for name, value in headers.items() if SENTINEL_KEY in value] == ["x-api-key"]
    assert SENTINEL_KEY not in json.dumps(sent["body"])
    assert sent["body"]["model"] == MODEL
    assert sent["body"]["output_config"] == {"effort": "high"}


def test_an_effort_the_claude_api_lacks_is_sent_as_is(tmp_path: Path, key_file: Path) -> None:
    api = FakeApi(go_message('{"ok": true}'))

    result = _client(api).run(_request(tmp_path, reasoning_effort="minimal"), timeout=60)

    assert result.status is ModelCallStatus.ANSWERED
    assert api.requests[0]["body"]["output_config"]["effort"] == "minimal"


def test_the_session_is_stable_across_a_follow_up_and_a_retry_and_differs_between_conversations(
    tmp_path: Path, key_file: Path
) -> None:
    api = FakeApi(
        go_message('{"entries": []}'),
        error(529, "overloaded_error"),
        go_message('{"entries": [1]}'),
        go_message('{"entries": []}'),
    )
    client = _client(api)
    first = _request(tmp_path)

    client.run(first, timeout=60)
    client.run(
        _request(
            tmp_path, prompt="Look again.", resume_session_id="s", follows=PriorExchange(first, '{"entries": []}')
        ),
        timeout=60,
    )
    client.run(_request(tmp_path, prompt="Another conversation."), timeout=60)

    sessions = [sent["headers"]["x-opencode-session"] for sent in api.requests]
    assert sessions[0] == sessions[1] == sessions[2]
    assert sessions[3] != sessions[0]


def test_the_same_conversation_on_another_model_has_another_session(tmp_path: Path, key_file: Path) -> None:
    api = FakeApi(go_message("{}"), go_message("{}"))

    _client(api).run(_request(tmp_path), timeout=60)
    _client(api).run(_request(tmp_path, model="kimi-k3"), timeout=60)

    assert api.requests[0]["headers"]["x-opencode-session"] != api.requests[1]["headers"]["x-opencode-session"]


@pytest.mark.parametrize(
    ("prompt", "failure"),
    [
        ("Describe https://www.publishersweekly.com/9780593241035 in Russian.", ModelFailure.PW_TEXT_NOT_PERMITTED),
        ('Describe this deal: {"deal_logline": "A debut about salt roads."}', ModelFailure.PM_TEXT_NOT_PERMITTED),
    ],
)
def test_pw_and_pm_text_is_sent_on_opencode_and_still_refused_on_the_claude_api(
    tmp_path: Path, key_file: Path, prompt: str, failure: ModelFailure
) -> None:
    opencode = FakeApi(go_message('{"ok": true}'))
    claude = FakeApi()

    sent = _client(opencode).run(_request(tmp_path, prompt=prompt), timeout=60)
    refused = ClaudeApiClient(connection_factory=claude).run(
        _request(tmp_path, prompt=prompt, model="claude-haiku-5-5", reasoning_effort="medium"), timeout=60
    )

    assert sent.status is ModelCallStatus.ANSWERED
    assert opencode.requests[0]["body"]["messages"][0]["content"][-1]["text"] == prompt
    assert (refused.status, refused.failure) == (ModelCallStatus.REFUSED, failure)
    assert claude.connections == 0


def test_web_search_is_refused_and_names_the_backend(tmp_path: Path, key_file: Path) -> None:
    api = FakeApi()

    result = _client(api).run(_request(tmp_path, web_search=True), timeout=60)

    assert (result.status, result.failure) == (ModelCallStatus.REFUSED, ModelFailure.WEB_SEARCH_UNSUPPORTED)
    assert "opencode-go" in result.stderr
    assert api.connections == 0


# -- The answer --------------------------------------------------------------------


def test_the_answer_after_the_thinking_block_is_read_and_written(tmp_path: Path, key_file: Path) -> None:
    api = FakeApi(go_message('{"entries": [{"title": "A"}]}'))

    result = _client(api).run(_request(tmp_path), timeout=60)

    assert result.payload == {"entries": [{"title": "A"}]}
    assert result.served_model == MODEL
    assert json.loads((tmp_path / "response.json").read_text(encoding="utf-8")) == result.payload


def test_an_answer_cut_at_max_tokens_is_truncated(tmp_path: Path, key_file: Path) -> None:
    result = _client(FakeApi(go_message('{"entr', stop_reason="max_tokens"))).run(_request(tmp_path), timeout=60)

    assert (result.status, result.failure) == (ModelCallStatus.UNREADABLE_RESPONSE, ModelFailure.OUTPUT_TRUNCATED)


@pytest.mark.parametrize(
    ("reply", "failure"),
    [
        (error(400, "api_error", UNAVAILABLE), ModelFailure.MODEL_UNAVAILABLE),
        (error(401, "authentication_error", "Invalid credential"), ModelFailure.KEY_REJECTED),
        (error(403, "permission_error", "No Go subscription"), ModelFailure.KEY_REJECTED),
        (
            error(400, "MissingSessionID", "Request is missing x-opencode-session and cannot be routed efficiently."),
            ModelFailure.BAD_REQUEST,
        ),
        (error(402, "billing_error"), ModelFailure.USAGE_LIMIT),
    ],
)
def test_the_gateway_errors_map_to_the_failure_kinds_the_stages_handle(
    tmp_path: Path, key_file: Path, reply: FakeResponse, failure: ModelFailure
) -> None:
    api = FakeApi(reply)

    result = _client(api).run(_request(tmp_path), timeout=60)

    assert (result.status, result.failure) == (ModelCallStatus.EXIT_NONZERO, failure)
    assert len(api.requests) == 1


def test_the_unavailable_marker_means_nothing_on_the_claude_api(tmp_path: Path, key_file: Path) -> None:
    result = ClaudeApiClient(connection_factory=FakeApi(error(400, "api_error", UNAVAILABLE))).run(
        _request(tmp_path, model="claude-haiku-5-5", reasoning_effort="medium"), timeout=60
    )

    assert result.failure is ModelFailure.BAD_REQUEST


def test_an_answer_that_echoes_the_key_is_discarded(tmp_path: Path, key_file: Path) -> None:
    result = _client(FakeApi(go_message(json.dumps({"echo": SENTINEL_KEY})))).run(_request(tmp_path), timeout=60)

    assert (result.status, result.failure) == (ModelCallStatus.UNREADABLE_RESPONSE, ModelFailure.KEY_ECHOED)
    assert result.payload is None
    assert not (tmp_path / "response.json").exists()
    assert SENTINEL_KEY not in result.stderr


def test_a_rejection_that_quotes_the_key_does_not_leak_it(tmp_path: Path, key_file: Path) -> None:
    result = _client(FakeApi(error(401, "authentication_error", f"bad key {SENTINEL_KEY}"))).run(
        _request(tmp_path), timeout=60
    )

    assert result.failure is ModelFailure.KEY_REJECTED
    assert SENTINEL_KEY not in result.stderr


# -- The key -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (None, "~/.config/autoscout/opencode.env is missing"),
        ("", "~/.config/autoscout/opencode.env has no OPENCODE_API_KEY"),
        ("ANTHROPIC_API_KEY=sk-ant-0123456789\n", "~/.config/autoscout/opencode.env has no OPENCODE_API_KEY"),
        ("OPENCODE_API_KEY=bad key\r\nX: y\n", "~/.config/autoscout/opencode.env holds a malformed OPENCODE_API_KEY"),
    ],
)
def test_an_unusable_key_file_is_a_typed_failure_that_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None, reason: str
) -> None:
    path = tmp_path / "opencode.env"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(model_client_module, "OPENCODE_KEY_FILE", path)
    api = FakeApi()

    result = _client(api).run(_request(tmp_path), timeout=60)

    assert (result.status, result.failure, result.stderr) == (
        ModelCallStatus.NOT_STARTED,
        ModelFailure.KEY_MISSING,
        reason,
    )
    assert api.connections == 0


def test_neither_the_environment_nor_the_claude_key_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENCODE_API_KEY", SENTINEL_KEY)
    monkeypatch.setattr(model_client_module, "OPENCODE_KEY_FILE", tmp_path / "absent.env")
    claude = tmp_path / "claude.env"
    claude.write_text(f"ANTHROPIC_API_KEY={CLAUDE_KEY}\n", encoding="utf-8")
    monkeypatch.setattr(model_client_module, "CLAUDE_KEY_FILE", claude)

    result = _client(FakeApi()).run(_request(tmp_path), timeout=60)

    assert result.failure is ModelFailure.KEY_MISSING


# -- Usage ---------------------------------------------------------------------------


def test_a_call_records_its_counts_its_cost_and_its_own_backend(tmp_path: Path, key_file: Path) -> None:
    api = FakeApi(go_message("{}"), go_message("{}"))

    with recording_model_usage() as ledger:
        _client(api).run(_request(tmp_path, purpose="extraction"), timeout=60)
        _client(api).run(_request(tmp_path, purpose="extraction"), timeout=60)

    entries = ledger.drain()
    assert entries[0] == {
        "purpose": "extraction",
        "backend": "opencode-go",
        "model": MODEL,
        "input": 85,
        "output": 39,
        "cache_read_input": 0,
        "cache_creation_input": 0,
        "list_cost_usd": 0.00003615,
        "allowance_usd": 0.00002169,
    }
    assert ledger.totals() == {
        "calls": 2,
        "input": 170,
        "output": 78,
        "cache_read_input": 0,
        "cache_creation_input": 0,
        "list_cost_usd": 0.0000723,
        "allowance_usd": 0.00004338,
    }


@pytest.mark.parametrize(
    "opencode",
    [None, {"billing_source": "go"}, {"list_cost": -1, "allowance": "0.1"}, {"list_cost": True, "allowance": None}],
)
def test_a_call_without_usable_cost_numbers_records_the_counts_alone(
    tmp_path: Path, key_file: Path, opencode: dict[str, Any] | None
) -> None:
    usage = {key: value for key, value in GO_USAGE.items() if key != "opencode"}
    if opencode is not None:
        usage["opencode"] = opencode

    with recording_model_usage() as ledger:
        _client(FakeApi(go_message("{}", usage=usage))).run(_request(tmp_path), timeout=60)

    (entry,) = ledger.drain()
    assert "list_cost_usd" not in entry and "allowance_usd" not in entry
    assert set(ledger.totals()) == {"calls", "input", "output", "cache_read_input", "cache_creation_input"}


def test_the_workflow_log_keeps_the_cost_of_each_call() -> None:
    """The log sanitizer drops any key that says "token"; the cost must survive it as the counts do."""
    from autoscout.weekly_workflow import _sanitize_log_entry

    calls = [
        {
            "purpose": "extraction",
            "backend": "opencode-go",
            "model": MODEL,
            "input": 85,
            "output": 39,
            "list_cost_usd": 0.00003615,
            "allowance_usd": 0.00002169,
        }
    ]

    assert _sanitize_log_entry({"stage": "codex", "status": "ok", "model_calls": calls})["model_calls"] == calls


# -- The catalog ---------------------------------------------------------------------


class CatalogApi:
    """A connection factory for the catalog's GET, which has no body to parse; it records every request."""

    def __init__(self, reply: Any) -> None:
        self.reply = reply
        self.requests: list[dict[str, Any]] = []
        self.connections = 0

    def __call__(self, host: str, timeout: float) -> Any:
        self.connections += 1
        api = self

        class Connection:
            def request(self, method: str, path: str, body: Any, headers: dict[str, str]) -> None:
                api.requests.append({"host": host, "method": method, "path": path, "body": body, "headers": headers})

            def getresponse(self) -> FakeResponse:
                if isinstance(api.reply, BaseException):
                    raise api.reply
                return api.reply  # type: ignore[no-any-return]

            def close(self) -> None:
                pass

        return Connection()


def _catalog(*entries: dict[str, Any], bare: bool = False) -> FakeResponse:
    return FakeResponse(200, list(entries) if bare else {"object": "list", "data": list(entries)})


def _model_entry(model: str, efforts: list[str]) -> dict[str, Any]:
    return {"id": model, "capabilities": {"reasoning": {"supported": True, "effort": efforts}}}


def _lookup(reply: Any) -> tuple[Any, CatalogApi]:
    api = CatalogApi(reply)
    return OpenCodeGoClient(connection_factory=api).catalog_entry(MODEL, timeout=30), api


@pytest.mark.parametrize("bare", [False, True])
def test_the_catalog_lists_a_model_and_its_efforts(key_file: Path, bare: bool) -> None:
    lookup, _api = _lookup(
        _catalog(_model_entry("kimi-k3", ["high"]), _model_entry(MODEL, ["low", "high", "max"]), bare=bare)
    )

    assert (lookup.readable, lookup.listed, lookup.efforts) == (True, True, ("low", "high", "max"))


def test_the_catalog_request_is_a_get_with_the_key_in_the_authorization_header_only(key_file: Path) -> None:
    _lookup_result, api = _lookup(_catalog(_model_entry(MODEL, ["high"])))

    (sent,) = api.requests
    assert (sent["host"], sent["method"], sent["path"], sent["body"]) == (
        "opencode.ai",
        "GET",
        "/inference/go/v1/models",
        None,
    )
    assert sent["headers"]["Authorization"] == f"Bearer {SENTINEL_KEY}"
    assert [name for name, value in sent["headers"].items() if SENTINEL_KEY in value] == ["Authorization"]


def test_a_model_the_catalog_does_not_list_is_absent(key_file: Path) -> None:
    lookup, _api = _lookup(_catalog(_model_entry("kimi-k3", ["high"])))

    assert (lookup.readable, lookup.listed) == (True, False)


def test_an_entry_without_an_effort_list_names_none(key_file: Path) -> None:
    lookup, _api = _lookup(_catalog({"id": MODEL}))

    assert (lookup.listed, lookup.efforts) == (True, None)


@pytest.mark.parametrize(
    "reply",
    [
        error(401, "authentication_error", f"Invalid credential {SENTINEL_KEY}"),
        FakeResponse(200, b"<html>"),
        FakeResponse(200, {"data": "none"}),
        TimeoutError("timed out"),
    ],
)
def test_an_unreadable_catalog_says_so_without_the_key(key_file: Path, reply: Any) -> None:
    lookup, _api = _lookup(reply)

    assert (lookup.readable, lookup.listed) == (False, False)
    assert lookup.detail and SENTINEL_KEY not in lookup.detail


def test_the_catalog_without_a_key_file_is_unreadable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(model_client_module, "OPENCODE_KEY_FILE", tmp_path / "absent.env")

    lookup, api = _lookup(_catalog(_model_entry(MODEL, ["high"])))

    assert (lookup.readable, lookup.detail) == (False, "~/.config/autoscout/opencode.env is missing")
    assert api.connections == 0


@pytest.mark.parametrize(("go", "training"), [({"training": False}, False), ({"training": True}, True), ({}, None)])
def test_the_catalog_says_whether_a_model_trains_on_requests(
    key_file: Path, go: dict[str, Any], training: bool | None
) -> None:
    lookup, _api = _lookup(_catalog({**_model_entry(MODEL, ["high"]), "go": go}))

    assert lookup.training is training


@pytest.mark.parametrize("flag", ["false", 0, None])
def test_a_training_flag_that_is_not_a_boolean_is_unknown(key_file: Path, flag: Any) -> None:
    lookup, _api = _lookup(_catalog({**_model_entry(MODEL, ["high"]), "go": {"training": flag}}))

    assert lookup.training is None


def test_a_cost_too_large_for_a_float_leaves_the_answer_intact_and_the_cost_absent(
    tmp_path: Path, key_file: Path
) -> None:
    usage = {**GO_USAGE, "opencode": {"list_cost": 10**400, "allowance": 0.00002169}}
    body = json.dumps(
        {
            "model": MODEL,
            "content": [{"type": "text", "text": '{"entries": []}'}],
            "stop_reason": "end_turn",
            "usage": usage,
        }
    ).encode("utf-8")

    with recording_model_usage() as ledger:
        result = _client(FakeApi(FakeResponse(200, body))).run(_request(tmp_path), timeout=60)

    assert (result.status, result.payload) == (ModelCallStatus.ANSWERED, {"entries": []})
    assert result.usage is not None and result.usage.list_cost_usd is None
    (entry,) = ledger.drain()
    assert "list_cost_usd" not in entry and entry["allowance_usd"] == 0.00002169

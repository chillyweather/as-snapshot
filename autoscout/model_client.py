"""The one place that builds and runs a model call (Issues #1018, #1149).

Every model call of AutoScout used to assemble its own ``codex exec`` command
line: extraction and its empty-answer follow-up, description enrichment,
description adjudication, the description-model qualification, original-edition
completion and the Stage 0 probe.  Each repeated the sandbox mode, the
repository check, the model and effort flags and the output handling, so a
sandbox flag forgotten at one site was a security regression nobody would see,
and switching the model provider meant editing every site.

A caller now describes the call as a :class:`ModelRequest` and asks the client
for a finished call (:meth:`CodexCliClient.run`, :meth:`ClaudeApiClient.run`),
or, on the Codex CLI only, for the command line.  The Codex client always runs
the model read-only: no request field can widen the sandbox.  The Claude API
client gives the model no tool at all.

The backend is chosen per pin entry of ``configs/codex-model-pin.json``
(:attr:`CodexModelPin.backend`):

- ``codex-cli`` (the default): the Codex CLI on the operator's ChatGPT
  subscription.  The model reads the files named in the prompt from the
  working directory itself.
- ``claude-api`` (Issue #1149): direct HTTPS calls to the Claude API with the
  standard library.  The key is read from ``~/.config/autoscout/claude.env``
  and nowhere else, and it reaches nothing but the request header.  The files
  a request names in :attr:`ModelRequest.input_files` are read from the
  working directory and sent in the request.  The API is stateless, so a
  follow-up resends the earlier exchange (:attr:`ModelRequest.follows`).
  Web search is refused, and so is any request whose content mentions
  publishersweekly.com or carries a Publishers Marketplace deal logline:
  neither permission covers this provider.
- ``opencode-go`` (Issue #1065): direct HTTPS calls to OpenCode Go, which
  serves models such as DeepSeek in the Claude API's message format.  The same
  client code runs it (:class:`OpenCodeGoClient`); what differs is the host,
  the key file (``~/.config/autoscout/opencode.env``), two headers OpenCode
  asks for, the effort (checked against the model catalog in Stage 0, not
  here) and the PW and PM texts, which the operator allowed on this route on
  2026-11-25.  Web search is refused here too.
- ``opencode-cli`` (Issue #1065): the OpenCode agent CLI (``opencode run``)
  with a model on the operator's OpenCode Go subscription and OpenCode's own
  ``websearch`` tool (Exa), for description adjudication alone
  (:class:`OpenCodeCliClient`).  The input files and the output schema go
  into the message; every other tool, page fetching included, is denied by
  the call's own config.  The Exa key is read from
  ``~/.config/autoscout/exa.env`` into the child's environment.

Two callers supervise the Codex process themselves and take only the command
line: extraction, whose progress lease reads the Codex rollout while the call
runs, and the description-model qualification, which kills every running call
when a comparison is aborted.  On an API backend they call
:meth:`ClaudeApiClient.run` instead, and :meth:`ClaudeApiClient.abort` closes
every running request.  Everything else calls ``run`` on any backend.

Each call that answered on an API backend records its token counts, and on
OpenCode Go the cost it reports, into every open :func:`recording_model_usage`
ledger, so a weekly run can put the cost of each call into its workflow log.
An OpenCode CLI call records the same, plus its completed web search count,
whenever it printed any event.  The Codex CLI reports no counts.

While a weekly run records a Run Tape (#1362), every call any client runs is
reported, with its question, its answer, the response file it left and its
timing, to each open :func:`recording_model_calls` recorder
(:class:`TapedModelCall`).  A failed call is an answer like any other: a
timeout, a refusal, an HTTP error or a non-zero exit is the result the call
returned, and a call that raised is recorded as the failure it raised
(#1365, :mod:`autoscout.recorded_failure`).  With no recorder open, ``run``
does exactly what it did before.

A Night Replay of a taped night (#1363) is the mirror at the same place:
while an :func:`answering_model_calls` responder is open, no call runs at all.
Each call returns the answer the tape recorded for its question, with the
response file it left, or raises the failure the call raised on the night; a
question the tape has no answer for raises from the responder and never falls
through to a real call.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import math
import os
import re
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any
from typing import Protocol

from autoscout import elapsed_time
from autoscout.codex_model_pin import CLAUDE_API_BACKEND
from autoscout.codex_model_pin import CLAUDE_API_EFFORTS
from autoscout.codex_model_pin import CODEX_CLI_BACKEND
from autoscout.codex_model_pin import DEFAULT_BACKEND
from autoscout.codex_model_pin import OPENCODE_CLI_BACKEND
from autoscout.codex_model_pin import OPENCODE_GO_BACKEND
from autoscout.codex_model_pin import ModelPinError
from autoscout.codex_model_pin import load_description_model_pin
from autoscout.codex_model_pin import model_unavailable_in
from autoscout.codex_model_pin import usage_limit_in
from autoscout.egress_proxy import EgressProxy
from autoscout.egress_proxy import EgressProxyError
from autoscout.secret_redaction import redact_secrets

# A web-search tool is a model tool, so the read-only sandbox still permits it.
_WEB_SEARCH_CONFIG = "tools.web_search=true"
_READ_ONLY = "read-only"


@dataclass(frozen=True)
class ModelRequest:
    """One model call: what to ask, where to answer, and what the model may use.

    ``isolated`` keeps the operator's Codex home out of the call and does not
    persist its session.  ``resume_session_id`` continues an earlier Codex
    session instead of starting a new one; a resumed call keeps that session's
    working directory, so ``working_dir`` and ``output_schema_path`` stay unset
    there.

    The last four fields change nothing on the Codex CLI, whose command line
    stays exactly what it was before them:

    - ``input_files`` names the files in ``working_dir`` the prompt tells the
      model to read.  The Codex CLI reads them itself; the Claude API backend
      sends their content in the request.
    - ``max_output_tokens`` caps the answer on the Claude API, thinking
      included; 0 takes :data:`CLAUDE_DEFAULT_MAX_OUTPUT_TOKENS`.
    - ``follows`` is the earlier exchange a follow-up continues.  The Claude
      API keeps no session, so its backend resends that exchange; the Codex
      CLI continues ``resume_session_id`` instead.
    - ``purpose`` names the stage in the usage ledger.
    - ``subject`` names the book in the usage ledger, so each call's web
      searches can be read per book.
    """

    prompt: str
    response_path: Path
    model: str = ""
    reasoning_effort: str = ""
    working_dir: Path | None = None
    output_schema_path: Path | None = None
    web_search: bool = False
    isolated: bool = False
    disabled_features: tuple[str, ...] = ()
    resume_session_id: str = ""
    input_files: tuple[str, ...] = ()
    max_output_tokens: int = 0
    follows: PriorExchange | None = None
    purpose: str = ""
    subject: str = ""


@dataclass(frozen=True)
class PriorExchange:
    """An earlier request and the answer it got, for a follow-up on a stateless API."""

    request: ModelRequest
    answer: str


class ModelCallStatus(StrEnum):
    """How one finished model call ended."""

    ANSWERED = "answered"
    TIMEOUT = "timeout"
    NOT_STARTED = "not_started"
    EXIT_NONZERO = "exit_nonzero"
    UNREADABLE_RESPONSE = "unreadable_response"
    # The client refused the request before anything left this machine.
    REFUSED = "refused"


class ModelFailure(StrEnum):
    """Why a call failed, in terms every stage can act on, whichever backend ran it."""

    NONE = ""
    # The model cannot be served: a retired or unknown model, or one the
    # account cannot use.  No other call of the run would fare better.
    MODEL_UNAVAILABLE = "model_unavailable"
    # The account has no capacity left: the Codex usage limit, exhausted API
    # credit, the API spend cap, or a rate limit that outlasted its retries.
    USAGE_LIMIT = "usage_limit"
    # The API key file is missing, has no key, or holds an unusable one.
    KEY_MISSING = "key_missing"
    # The API rejected the key (401) or the key lacks access (403).
    KEY_REJECTED = "key_rejected"
    # The request mentions publishersweekly.com, which this backend may not receive.
    PW_TEXT_NOT_PERMITTED = "pw_text_not_permitted"
    # The request carries a Publishers Marketplace deal logline, which this
    # backend may not receive either (docs/agents/contracts/pm-precollection.md).
    PM_TEXT_NOT_PERMITTED = "pm_text_not_permitted"
    WEB_SEARCH_UNSUPPORTED = "web_search_unsupported"
    # The output schema uses a feature the API's structured output lacks.
    SCHEMA_UNSUPPORTED = "schema_unsupported"
    # A request this backend cannot express: no model, an unknown effort, an
    # input file it cannot read, a resume without the earlier exchange.
    UNSUPPORTED_REQUEST = "unsupported_request"
    BAD_REQUEST = "bad_request"
    SERVICE_ERROR = "service_error"
    CONNECTION_FAILED = "connection_failed"
    OUTPUT_TRUNCATED = "output_truncated"
    MODEL_REFUSED = "model_refused"
    ABORTED = "aborted"
    # The answer contained the API key; it is discarded, never written or returned.
    KEY_ECHOED = "key_echoed"
    # The web search key file (Exa, for the OpenCode CLI) is missing, has no
    # key, or holds an unusable one.
    SEARCH_KEY_MISSING = "search_key_missing"
    # The call used more web searches than one call may, and was stopped.
    TOOL_CAP_EXCEEDED = "tool_cap_exceeded"
    # The model used a tool the call does not allow, so the call's permissions
    # were not applied; it was stopped at once.
    TOOL_NOT_ALLOWED = "tool_not_allowed"
    # The OpenCode binary is a version the backend's isolation was not verified on.
    CLI_VERSION_UNVERIFIED = "cli_version_unverified"
    # The egress proxy every OpenCode CLI call goes through could not start.
    EGRESS_PROXY_FAILED = "egress_proxy_failed"


@dataclass(frozen=True)
class ModelUsage:
    """The token counts one answered API call reported.

    OpenCode Go also reports what the call cost in US dollars: ``list_cost_usd``
    at list price and ``allowance_usd`` taken from the subscription's
    allowance.  Both are ``None`` when the answer did not report them.

    The OpenCode CLI also counts the ``websearch`` calls that completed
    (``web_searches``): every search is paid on the operator's Exa account.
    It is ``None`` on every other backend, and the record then lacks it.
    """

    input: int
    output: int
    cache_read_input: int = 0
    cache_creation_input: int = 0
    list_cost_usd: float | None = None
    allowance_usd: float | None = None
    web_searches: int | None = None

    def as_record(self) -> dict[str, int | float]:
        # No key says "token": the workflow log sanitizer drops such keys.
        record: dict[str, int | float] = {
            "input": self.input,
            "output": self.output,
            "cache_read_input": self.cache_read_input,
            "cache_creation_input": self.cache_creation_input,
        }
        if self.list_cost_usd is not None:
            record["list_cost_usd"] = self.list_cost_usd
        if self.allowance_usd is not None:
            record["allowance_usd"] = self.allowance_usd
        if self.web_searches is not None:
            record["web_searches"] = self.web_searches
        return record


# The cost fields of a usage record, present only when the backend reported them.
_COST_FIELDS = ("list_cost_usd", "allowance_usd")
# The tool counts of a usage record, present only on the OpenCode CLI.
_TOOL_COUNT_FIELDS = ("web_searches",)


@dataclass(frozen=True)
class ModelCallResult:
    """The outcome of one call, on either backend.

    ``payload`` is the parsed JSON answer and is set only when ``status`` is
    ``ANSWERED``; the caller validates its shape.  ``spawn_error`` is set only
    for a Codex ``NOT_STARTED``.  ``failure`` names why a call failed; the
    Codex client reads it from the CLI's stderr markers, the Claude API client
    from the HTTP status and error type.  On the Claude API ``returncode`` is
    the HTTP status of a failed response, ``stderr`` a bounded diagnostic
    that never carries a request header, ``usage`` the token counts and
    ``served_model`` the model the API says answered.
    """

    status: ModelCallStatus
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    payload: Any = None
    spawn_error: OSError | None = None
    failure: ModelFailure = ModelFailure.NONE
    usage: ModelUsage | None = None
    served_model: str = ""


class ModelBackendError(ModelPinError):
    """The configured backend is not one this client can run."""


class CodexCliClient:
    """The Codex CLI backend: ``codex exec`` in the read-only sandbox."""

    backend = CODEX_CLI_BACKEND

    def command(self, request: ModelRequest) -> list[str]:
        """Return the ``codex exec`` command line for *request*."""
        command = ["codex", "exec"]
        if request.resume_session_id:
            command += ["resume", request.resume_session_id]
        if request.web_search:
            command += ["-c", _WEB_SEARCH_CONFIG]
        if request.resume_session_id:
            # ``codex exec resume`` takes no --sandbox flag; the config key
            # sets the same mode.
            command += ["-c", f'sandbox_mode="{_READ_ONLY}"']
        else:
            command += ["--sandbox", _READ_ONLY]
        command.append("--skip-git-repo-check")
        if request.isolated:
            command += ["--ephemeral", "--ignore-user-config"]
        for feature in request.disabled_features:
            command += ["--disable", feature]
        if request.model:
            # ``-m`` takes the next argument as its value, so a strange model
            # name can only ever be a bad model name, never another flag.
            command += ["-m", request.model]
        if request.reasoning_effort:
            # Quoted so the CLI parses it as a TOML string; every caller passes
            # a shape-checked effort, so the quoting cannot be broken.
            command += ["-c", f'model_reasoning_effort="{request.reasoning_effort}"']
        command += ["--output-last-message", str(request.response_path)]
        if request.working_dir is not None:
            command += ["-C", str(request.working_dir)]
        if request.output_schema_path is not None:
            command += ["--output-schema", str(request.output_schema_path)]
        command.append(request.prompt)
        return command

    def run(
        self,
        request: ModelRequest,
        *,
        timeout: float,
        runner: Callable[..., Any] | None = None,
    ) -> ModelCallResult:
        """Run *request* to completion within *timeout* seconds.

        ``runner`` replaces :func:`subprocess.run` and is called with the same
        arguments; it is the seam tests use.
        """
        return TapedModelCall(self.backend, request).result_of(
            lambda: self._run(request, timeout=timeout, runner=runner)
        )

    def _run(self, request: ModelRequest, *, timeout: float, runner: Callable[..., Any] | None) -> ModelCallResult:
        run = runner if runner is not None else subprocess.run
        try:
            completed = run(self.command(request), capture_output=True, text=True, check=False, timeout=timeout)
        except (subprocess.TimeoutExpired, TimeoutError):
            # TimeoutError is an OSError, so it is caught first.
            return ModelCallResult(ModelCallStatus.TIMEOUT)
        except OSError as exc:
            return ModelCallResult(ModelCallStatus.NOT_STARTED, spawn_error=exc)
        return codex_cli_result(
            request,
            completed.returncode,
            str(getattr(completed, "stdout", "") or ""),
            str(getattr(completed, "stderr", "") or ""),
        )


def codex_cli_result(request: ModelRequest, returncode: int, stdout: str, stderr: str) -> ModelCallResult:
    """The result of a ``codex exec`` run of *request* that ended with *returncode*.

    Shared by :meth:`CodexCliClient.run` and by extraction, which supervises
    the Codex process itself and records its call on a Run Tape (#1362).
    """
    if returncode != 0:
        return ModelCallResult(ModelCallStatus.EXIT_NONZERO, returncode, stdout, stderr, failure=codex_failure(stderr))
    try:
        payload = json.loads(request.response_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ModelCallResult(ModelCallStatus.UNREADABLE_RESPONSE, returncode, stdout, stderr)
    return ModelCallResult(ModelCallStatus.ANSWERED, returncode, stdout, stderr, payload)


def codex_failure(stderr: str) -> ModelFailure:
    """Return what a failed Codex call's stderr says about why it failed."""
    if model_unavailable_in(stderr):
        return ModelFailure.MODEL_UNAVAILABLE
    if usage_limit_in(stderr):
        return ModelFailure.USAGE_LIMIT
    return ModelFailure.NONE


# -- Claude API ----------------------------------------------------------------

CLAUDE_API_HOST = "api.anthropic.com"
CLAUDE_API_PATH = "/v1/messages"
CLAUDE_API_VERSION = "2026-10-21"
CLAUDE_KEY_NAME = "ANTHROPIC_API_KEY"
# The only place the key is read from.  The environment is deliberately not
# consulted: an agent session that launches a run may carry its own key there.
CLAUDE_KEY_FILE = Path.home() / ".config" / "autoscout" / "claude.env"
CLAUDE_KEY_FILE_DISPLAY = "~/.config/autoscout/claude.env"
# Room for the adaptive thinking the model does before it answers, plus a
# description batch or an original-edition proposal list.  Extraction asks for
# more through ``max_output_tokens``.
CLAUDE_DEFAULT_MAX_OUTPUT_TOKENS = 16_000
# A non-streaming answer of the largest allowed size is well under this.
CLAUDE_MAX_RESPONSE_BYTES = 8 * 1024 * 1024
# Retries after a rate limit with a retry-after, an overloaded or failing
# service, or a dropped connection.  Each waits inside the caller's timeout.
CLAUDE_MAX_RETRIES = 2
CLAUDE_RETRY_BACKOFF_SECONDS = 2.0
_DIAGNOSTIC_LIMIT = 300
_KEY_SHAPE = re.compile(r"^[A-Za-z0-9_\-]{8,512}$")
_FILE_NAME_SHAPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504, 529})
_SPEND_CAP_CODE = "enforced_spend_limit_reached"

# -- OpenCode Go (Issue #1065) ----------------------------------------------------
# OpenCode Go serves its models in the Claude API's message format, so the
# Claude client sends to it; these are the values that differ.
OPENCODE_GO_HOST = "opencode.ai"
OPENCODE_GO_PATH = "/inference/go/anthropic/v1/messages"
# The model catalog: free, and the authority on each model's efforts.
OPENCODE_GO_MODELS_PATH = "/inference/go/v1/models"
OPENCODE_KEY_NAME = "OPENCODE_API_KEY"
OPENCODE_KEY_FILE = Path.home() / ".config" / "autoscout" / "opencode.env"
OPENCODE_KEY_FILE_DISPLAY = "~/.config/autoscout/opencode.env"
# OpenCode asks every client to name itself and to send one stable session
# value per conversation; a chat request without the session header is a 400.
OPENCODE_USER_AGENT = "autoscout/1.0"
OPENCODE_SESSION_HEADER = "x-opencode-session"
# The gateway answers an unknown model with a 400 that says so.
_OPENCODE_UNAVAILABLE_MARKERS = ("isn't included in opencode go",)

# The Publishers Weekly permission names the one provider that may receive PW
# text (docs/agents/contracts/pw-precollection.md); this backend is not it.
# Any mention of the host, a subdomain or a link included, refuses the call.
_PW_HOST = re.compile(r"(?<![a-z0-9-])publishersweekly\.com(?![a-z0-9-])", re.IGNORECASE)
# The PM permission names the pinned Codex model and DeepSeek as the only
# receivers of a deal logline.  The work-item encoder sends it under this key,
# and the PM logline prompt names it, so any request carrying one is refused.
_PM_DEAL_TEXT = re.compile(r"deal_logline", re.IGNORECASE)
# One body read waits at most this many bytes before the deadline is checked again.
_READ_CHUNK_BYTES = 65_536

# How every backend that sends file content tells the model where the files are.
_FILES_INLINE = (
    "Every file the task names is supplied above the task in a <file> element whose "
    "name attribute is the file name; read it there."
)
_SYSTEM_PROMPT = (
    f"You have no tools. {_FILES_INLINE} Reply with the JSON the task asks for and nothing "
    "else: no Markdown fence and no prose around it."
)
_FENCE = re.compile(r"^```[A-Za-z]*\s*\n(.*)\n```$", re.DOTALL)

# The JSON Schema subset the API's structured output takes.  A schema using
# anything else is refused, so no constraint is ever dropped silently.
_SCHEMA_KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "const",
        "anyOf",
        "allOf",
        "$ref",
        "$defs",
        "definitions",
        "description",
        "title",
        "format",
    }
)
_SCHEMA_FORMATS = frozenset(
    {"date-time", "time", "date", "duration", "email", "hostname", "uri", "ipv4", "ipv6", "uuid"}
)


class _Refusal(Exception):
    """A request this backend refuses before anything is sent."""

    def __init__(self, failure: ModelFailure, detail: str) -> None:
        super().__init__(detail)
        self.failure = failure
        self.detail = detail


def carries_pm_deal_text(text: str) -> bool:
    """Return whether *text* carries a Publishers Marketplace deal logline."""
    return bool(_PM_DEAL_TEXT.search(str(text or "")))


def mentions_publishers_weekly(text: str) -> bool:
    """Return whether *text* mentions the publishersweekly.com host or a subdomain of it."""
    return bool(_PW_HOST.search(str(text or "")))


def claude_output_schema(schema: Any) -> dict[str, Any]:
    """Return *schema* in the form the API's structured output takes, or raise ``ValueError``.

    One adaptation is made, and it changes no constraint: a list of types
    becomes an ``anyOf`` of single types.  Every object must forbid other
    properties, and any keyword outside the supported subset is refused.
    """
    if not isinstance(schema, dict):
        raise ValueError("schema is not an object")
    adapted: dict[str, Any] = _adapt_schema(schema, "$")
    return adapted


def _adapt_schema(node: Any, where: str) -> Any:
    if isinstance(node, list):
        return [_adapt_schema(item, f"{where}[{index}]") for index, item in enumerate(node)]
    if not isinstance(node, dict):
        return node
    unknown = sorted(set(node) - _SCHEMA_KEYWORDS)
    if unknown:
        raise ValueError(f"{where} uses {', '.join(unknown)}")
    if "format" in node and node["format"] not in _SCHEMA_FORMATS:
        raise ValueError(f"{where} uses format {str(node['format'])[:40]}")
    if "additionalProperties" in node and node["additionalProperties"] is not False:
        raise ValueError(f"{where} allows additional properties")
    types = node.get("type")
    if types == "object" or (isinstance(types, list) and "object" in types):
        if node.get("additionalProperties") is not False:
            raise ValueError(f"{where} does not forbid additional properties")
    adapted: dict[str, Any] = {}
    for key, value in node.items():
        if key in ("properties", "$defs", "definitions"):
            if not isinstance(value, dict):
                raise ValueError(f"{where}.{key} is not an object")
            adapted[key] = {name: _adapt_schema(child, f"{where}.{name}") for name, child in value.items()}
        elif key in ("items", "anyOf", "allOf"):
            adapted[key] = _adapt_schema(value, f"{where}.{key}")
        else:
            adapted[key] = value
    if isinstance(types, list):
        rest = {key: value for key, value in adapted.items() if key != "type"}
        branches = [{"type": kind} for kind in types]
        if "anyOf" in rest:
            return {"allOf": [{"anyOf": branches}, rest]}
        return {**rest, "anyOf": branches}
    return adapted


def read_claude_key(path: Path | None = None) -> tuple[str | None, str]:
    """Return the key from the key file and ``""``, or ``None`` and why it is unusable.

    The reason names the file and never its content.
    """
    return _read_key_file(CLAUDE_KEY_FILE if path is None else Path(path), CLAUDE_KEY_FILE_DISPLAY, CLAUDE_KEY_NAME)


def read_opencode_key(path: Path | None = None) -> tuple[str | None, str]:
    """Return the OpenCode Go key as :func:`read_claude_key` returns the Claude one."""
    return _read_key_file(
        OPENCODE_KEY_FILE if path is None else Path(path), OPENCODE_KEY_FILE_DISPLAY, OPENCODE_KEY_NAME
    )


def _read_key_file(key_path: Path, display: str, key_name: str) -> tuple[str | None, str]:
    try:
        lines = key_path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None, f"{display} is missing"
    except (OSError, UnicodeDecodeError):
        return None, f"{display} is unreadable"
    for line in lines:
        name, separator, value = line.partition("=")
        name = name.strip()
        if name.startswith("export "):
            name = name[len("export ") :].strip()
        value = value.strip().strip("'\"")
        if separator and name == key_name and value:
            if not _KEY_SHAPE.match(value):
                # A malformed value could break the header line, and the
                # exception that reports a bad header carries the value.
                return None, f"{display} holds a malformed {key_name}"
            return value, ""
    return None, f"{display} has no {key_name}"


def _https_connection(host: str, timeout: float) -> Any:
    return http.client.HTTPSConnection(host, timeout=timeout)


def _resolve(host: str) -> list[tuple[Any, ...]]:
    """Resolve *host*: the one step of a request no watchdog can cut short."""
    return socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)


def _new_socket(family: int, kind: int, proto: int) -> socket.socket:
    return socket.socket(family, kind, proto)


def _tls_context() -> ssl.SSLContext:
    """The TLS context of every request: the default one, certificate and hostname verification on."""
    return ssl.create_default_context()


class ClaudeApiClient:
    """The Claude API backend: one HTTPS request to the Messages API per call.

    The model gets no tool, no file system and no web.  ``key_file``,
    ``connection_factory``, ``monotonic``, ``sleep`` and ``watchdog`` are the
    seams tests use; ``connection_factory(host, timeout)`` returns an object
    shaped like :class:`http.client.HTTPSConnection`, and
    ``watchdog(seconds, action)`` starts a timer that runs *action* once the
    seconds pass and returns an object with ``cancel()``.
    """

    backend = CLAUDE_API_BACKEND
    # What differs between the API backends this class runs (Issue #1065).
    _host = CLAUDE_API_HOST
    _path = CLAUDE_API_PATH
    # The efforts the client accepts before sending; ``None`` leaves the
    # check to Stage 0.
    _efforts: tuple[str, ...] | None = CLAUDE_API_EFFORTS
    # Whether the PW and PM permissions forbid sending their text here.
    _refuses_pw_and_pm_text = True
    # Lowercased phrases of a 400 that mean the model cannot be served.
    _unavailable_markers: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        key_file: Path | None = None,
        connection_factory: Callable[[str, float], Any] | None = None,
        monotonic: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        watchdog: Callable[[float, Callable[[], None]], Any] | None = None,
    ) -> None:
        self._key_file = key_file
        self._watchdog = watchdog if watchdog is not None else _start_watchdog
        self._connection_factory = connection_factory
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        self._sleep = sleep if sleep is not None else time.sleep
        self._lock = threading.Lock()
        self._active: set[Any] = set()
        self._aborted = False

    def abort(self) -> None:
        """Close every running request, its body read included, and refuse new ones."""
        with self._lock:
            self._aborted = True
            active = list(self._active)
        for call in active:
            call.interrupt()

    def run(
        self,
        request: ModelRequest,
        *,
        timeout: float,
        runner: Callable[..., Any] | None = None,
    ) -> ModelCallResult:
        """Run *request* to completion within *timeout* seconds.

        ``runner`` is the Codex subprocess seam and is not used here.
        """
        del runner
        return TapedModelCall(self.backend, request).result_of(lambda: self._run(request, timeout=timeout))

    def _run(self, request: ModelRequest, *, timeout: float) -> ModelCallResult:
        deadline = self._monotonic() + max(0.0, float(timeout))
        try:
            body = self._body(request)
        except _Refusal as refusal:
            return _refused(refusal.failure, refusal.detail)
        key, reason = self._read_key()
        if key is None:
            return ModelCallResult(ModelCallStatus.NOT_STARTED, stderr=reason, failure=ModelFailure.KEY_MISSING)
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = self._headers(key, body)
        # One retry count per model call, whether a retry follows a dropped
        # connection or a retryable status: at most 1 + CLAUDE_MAX_RETRIES POSTs.
        retries = 0
        while True:
            outcome = self._send(payload, headers, deadline)
            if isinstance(outcome, ModelCallResult):
                return outcome
            if isinstance(outcome, _ConnectionFailed):
                wait = _retry_wait(None, retries)
                if retries < CLAUDE_MAX_RETRIES and self._monotonic() + wait < deadline:
                    retries += 1
                    self._sleep(wait)
                    continue
                return ModelCallResult(
                    ModelCallStatus.NOT_STARTED,
                    stderr=f"connection failed: {outcome.error_class}",
                    failure=ModelFailure.CONNECTION_FAILED,
                )
            status, retry_after, data = outcome
            if status == 200:
                return self._answer(request, data, key)
            failure, detail, retryable = _classify_error(status, retry_after, data, key, self._unavailable_markers)
            wait = _retry_wait(retry_after, retries)
            if retryable and retries < CLAUDE_MAX_RETRIES and self._monotonic() + wait < deadline:
                retries += 1
                self._sleep(wait)
                continue
            return ModelCallResult(ModelCallStatus.EXIT_NONZERO, status, stderr=detail, failure=failure)

    def _read_key(self) -> tuple[str | None, str]:
        return read_claude_key(CLAUDE_KEY_FILE if self._key_file is None else self._key_file)

    def _headers(self, key: str, body: dict[str, Any]) -> dict[str, str]:
        """Return the headers of a request with *body*; the key goes nowhere else."""
        del body
        return {
            "x-api-key": key,
            "anthropic-version": CLAUDE_API_VERSION,
            "content-type": "application/json",
        }

    def _send(
        self,
        payload: bytes | None,
        headers: dict[str, str],
        deadline: float,
        *,
        method: str = "POST",
        path: str = "",
    ) -> ModelCallResult | _ConnectionFailed | tuple[int, float | None, bytes]:
        """Send one request and return its status, retry-after and body, a dropped connection, or the call's end.

        The deadline bounds the whole request, not one socket operation: the
        socket gets what is left of it before the connect, the upload, the
        headers and every chunk of the body, and a watchdog shuts the socket
        down at the deadline itself, so a read that keeps receiving a byte at
        a time inside ``getresponse()`` or ``read()`` still ends there.  A
        passed deadline is a timeout and is never retried.
        """
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            return ModelCallResult(ModelCallStatus.TIMEOUT)
        factory = self._connection_factory if self._connection_factory is not None else _https_connection
        with self._lock:
            if self._aborted:
                return _refused(ModelFailure.ABORTED, "the client was aborted")
            call = _ActiveCall(factory(self._host, remaining))
            self._active.add(call)
        watchdog = self._watchdog(remaining, call.expire)
        try:
            connection = call.connection
            if isinstance(connection, http.client.HTTPSConnection):
                # Connected explicitly below: once an abort or the deadline closed it, a write raises
                # ``NotConnected`` instead of reconnecting and sending the request after all.
                connection.auto_open = 0
            if isinstance(connection, http.client.HTTPSConnection) and connection.sock is None:
                self._connect(call, connection, deadline)
            else:
                connect = getattr(connection, "connect", None)
                if callable(connect):
                    connect()
            # Kept: on ``Connection: close`` the response takes the socket from the connection.
            call.sock = getattr(connection, "sock", None)
            self._bound(call, deadline)
            connection.request(method, path or self._path, body=payload, headers=headers)
            self._bound(call, deadline)
            response = connection.getresponse()
            call.response = response
            status = int(response.status)
            retry_after = _retry_after(response.getheader("retry-after"))
            data = self._read_body(call, response, deadline)
            if call.expired:
                return ModelCallResult(ModelCallStatus.TIMEOUT)
            return status, retry_after, data
        except (_DeadlinePassed, TimeoutError):
            return ModelCallResult(ModelCallStatus.TIMEOUT)
        except (OSError, http.client.HTTPException, ValueError, AttributeError) as exc:
            # ``AttributeError`` too: ``http.client`` drops a response's file
            # when another thread closes it, and the next read fails on ``None``.
            # The exception text is never kept: only its class is safe.
            if call.expired:
                return ModelCallResult(ModelCallStatus.TIMEOUT)
            with self._lock:
                aborted = self._aborted
            if aborted:
                return ModelCallResult(
                    ModelCallStatus.NOT_STARTED, stderr="the client was aborted", failure=ModelFailure.ABORTED
                )
            return _ConnectionFailed(type(exc).__name__)
        finally:
            watchdog.cancel()
            with self._lock:
                self._active.discard(call)
            call.close()

    def _connect(self, call: _ActiveCall, connection: http.client.HTTPSConnection, deadline: float) -> None:
        """Connect *connection* so the watchdog can cut every step after the TCP connect.

        The TCP socket is registered with the call before the TLS handshake,
        so a handshake that never completes is shut down at the deadline.
        Verification is the default context's: certificate and hostname.
        """
        raw = self._open_socket(call, connection.host, deadline)
        # The handshake is deferred so the TLS socket is registered with the
        # call before it starts: the watchdog and ``abort()`` can then shut it
        # down mid-handshake. The default context still checks the certificate
        # and the hostname, in ``do_handshake()``.
        wrapped = _tls_context().wrap_socket(raw, server_hostname=connection.host, do_handshake_on_connect=False)
        call.sock = wrapped
        self._bound(call, deadline)
        wrapped.do_handshake()
        connection.sock = wrapped

    def _open_socket(self, call: _ActiveCall, host: str, deadline: float) -> Any:
        """Connect to each resolved address in turn inside what is left of the deadline.

        Each socket is registered with the call before its ``connect()``, so
        the watchdog can shut a stalled connect down; once the deadline has
        passed or the client aborted, no further address is tried.  The abort
        is checked again after the socket is registered: ``abort()`` sets its
        flag before it shuts the call's sockets down, so either it sees the
        socket or this check sees the flag.  When every address fails, the
        last connection error is raised.
        """
        last_error: OSError = OSError("no address resolved")
        for family, kind, proto, _name, address in _resolve(host):
            self._refuse_if_aborted()
            remaining = deadline - self._monotonic()
            if remaining <= 0 or call.expired:
                raise _DeadlinePassed
            sock = _new_socket(family, kind, proto)
            call.sock = sock
            self._refuse_if_aborted()
            try:
                sock.settimeout(remaining)
                sock.connect(address)
                return sock
            except OSError as exc:
                last_error = exc
                try:
                    sock.close()
                except OSError:
                    pass
                if call.expired or deadline - self._monotonic() <= 0:
                    raise _DeadlinePassed from exc
        raise last_error

    def _bound(self, call: _ActiveCall, deadline: float) -> None:
        """Give the socket what is left of the deadline, or raise once it has passed or the client aborted."""
        self._refuse_if_aborted()
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise _DeadlinePassed
        for sock in call.sockets():
            try:
                sock.settimeout(remaining)
            except (OSError, AttributeError):
                pass

    def _refuse_if_aborted(self) -> None:
        with self._lock:
            if self._aborted:
                raise ConnectionAbortedError("aborted")

    def _read_body(self, call: _ActiveCall, response: Any, deadline: float) -> bytes:
        """Read the body in chunks, checking the deadline before each, up to one byte past the limit."""
        chunks: list[bytes] = []
        size = 0
        while size <= CLAUDE_MAX_RESPONSE_BYTES:
            self._bound(call, deadline)
            chunk = response.read(min(_READ_CHUNK_BYTES, CLAUDE_MAX_RESPONSE_BYTES + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        declared = _declared_length(response)
        if declared is not None and size < declared:
            # The server dropped the connection partway through the body.
            raise ConnectionResetError("the response body ended early")
        return b"".join(chunks)

    def _body(self, request: ModelRequest) -> dict[str, Any]:
        """Return the request body, or raise ``_Refusal`` before anything is sent."""
        if request.web_search:
            raise _Refusal(ModelFailure.WEB_SEARCH_UNSUPPORTED, f"web search is not offered on {self.backend}")
        if not request.model:
            raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, f"{self.backend} needs an explicit model")
        if request.reasoning_effort and self._efforts is not None and request.reasoning_effort not in self._efforts:
            raise _Refusal(
                ModelFailure.UNSUPPORTED_REQUEST, f"{self.backend} has no effort {request.reasoning_effort!r}"
            )
        if request.resume_session_id and request.follows is None:
            raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, f"{self.backend} resumes only from the earlier exchange")
        messages = _messages(request)
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": request.max_output_tokens
            if request.max_output_tokens > 0
            else CLAUDE_DEFAULT_MAX_OUTPUT_TOKENS,
            "system": _SYSTEM_PROMPT,
            "messages": messages,
        }
        output_config: dict[str, Any] = {}
        if request.reasoning_effort:
            output_config["effort"] = request.reasoning_effort
        if request.output_schema_path is not None:
            try:
                schema = json.loads(Path(request.output_schema_path).read_text(encoding="utf-8"))
                output_config["format"] = {"type": "json_schema", "schema": claude_output_schema(schema)}
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, "the output schema is unreadable") from exc
            except ValueError as exc:
                raise _Refusal(ModelFailure.SCHEMA_UNSUPPORTED, f"structured output cannot express {exc}") from exc
        if output_config:
            body["output_config"] = output_config
        if not self._refuses_pw_and_pm_text:
            return body
        # Both guards read every string of the finished body, the output
        # schema included, so nothing leaves in a field they did not see.
        outgoing = list(_strings(body))
        if any(carries_pm_deal_text(text) for text in outgoing):
            raise _Refusal(
                ModelFailure.PM_TEXT_NOT_PERMITTED,
                f"the request carries a Publishers Marketplace deal logline, which {self.backend} may not receive",
            )
        if any(mentions_publishers_weekly(text) for text in outgoing):
            raise _Refusal(
                ModelFailure.PW_TEXT_NOT_PERMITTED,
                f"the request mentions publishersweekly.com, which {self.backend} may not receive",
            )
        return body

    def _answer(self, request: ModelRequest, data: bytes, key: str) -> ModelCallResult:
        """Read a 200 response: check why it stopped, then write and parse the answer."""
        if len(data) > CLAUDE_MAX_RESPONSE_BYTES:
            return ModelCallResult(ModelCallStatus.UNREADABLE_RESPONSE, 200, stderr="response too large")
        try:
            message = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ModelCallResult(ModelCallStatus.UNREADABLE_RESPONSE, 200, stderr="response is not JSON")
        if not isinstance(message, dict):
            return ModelCallResult(ModelCallStatus.UNREADABLE_RESPONSE, 200, stderr="response is not an object")
        usage = _usage(message.get("usage"))
        served_model = _scrub(str(message.get("model") or ""), key)[:128]
        if usage is not None:
            _record_usage(request, self.backend, served_model or request.model, usage)
        stop_reason = str(message.get("stop_reason") or "")
        common: dict[str, Any] = {"returncode": 200, "usage": usage, "served_model": served_model}
        if stop_reason == "max_tokens":
            return ModelCallResult(
                ModelCallStatus.UNREADABLE_RESPONSE,
                stderr="the answer was cut at max_tokens",
                failure=ModelFailure.OUTPUT_TRUNCATED,
                **common,
            )
        if stop_reason == "refusal":
            return ModelCallResult(
                ModelCallStatus.UNREADABLE_RESPONSE,
                stderr="the model declined the request",
                failure=ModelFailure.MODEL_REFUSED,
                **common,
            )
        if stop_reason not in ("end_turn", "stop_sequence"):
            return ModelCallResult(
                ModelCallStatus.UNREADABLE_RESPONSE, stderr=f"stop_reason {_scrub(stop_reason, key)[:40]!r}", **common
            )
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        text = "".join(
            str(block.get("text") or "") for block in blocks if isinstance(block, dict) and block.get("type") == "text"
        ).strip()
        fenced = _FENCE.match(text)
        if fenced:
            text = fenced.group(1).strip()
        if key and key in text:
            # Never written, returned or resent in a follow-up.
            return ModelCallResult(
                ModelCallStatus.UNREADABLE_RESPONSE,
                stderr="the answer contained the API key and was discarded",
                failure=ModelFailure.KEY_ECHOED,
                **common,
            )
        try:
            request.response_path.write_text(text, encoding="utf-8")
        except OSError:
            return ModelCallResult(
                ModelCallStatus.UNREADABLE_RESPONSE, stderr="the answer could not be written", **common
            )
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            return ModelCallResult(ModelCallStatus.UNREADABLE_RESPONSE, stderr="the answer is not JSON", **common)
        return ModelCallResult(ModelCallStatus.ANSWERED, payload=payload, **common)


@dataclass(frozen=True)
class CatalogLookup:
    """What the OpenCode Go catalog says about one model.

    ``readable`` is false when the catalog could not be read or had an
    unexpected shape; ``detail`` then says why, without the key.  ``efforts``
    is ``None`` when the entry does not list them.  ``training`` is the
    entry's ``go.training`` flag, whether the model may train on requests,
    and ``None`` when the entry does not say.
    """

    readable: bool
    listed: bool = False
    efforts: tuple[str, ...] | None = None
    detail: str = ""
    training: bool | None = None


class CatalogVerdict(StrEnum):
    """What the catalog says about running one model and effort on OpenCode Go."""

    VERIFIED = "verified"
    MODEL_NOT_LISTED = "model_not_listed"
    # The model may train on requests, and PW text is sent on this backend:
    # the PW permission forbids any use for training.
    TRAINS_ON_REQUESTS = "trains_on_requests"
    EFFORT_NOT_LISTED = "effort_not_listed"
    # The catalog could not be read, or its entry lists no efforts or no training flag.
    UNVERIFIED = "unverified"


@dataclass(frozen=True)
class CatalogCheck:
    """A :class:`CatalogVerdict` and a sentence fragment that explains it."""

    verdict: CatalogVerdict
    reason: str = ""


def check_against_catalog(lookup: CatalogLookup, model: str, effort: str) -> CatalogCheck:
    """Judge *model* at *effort* by the catalog: the one rule Stage 0 and qualification share.

    A model the catalog does not list, one it marks as training on requests,
    and an effort it does not list for the model are refused; anything the
    catalog does not say is unverified, never verified.
    """
    catalog = "the OpenCode Go model catalog"
    if not lookup.readable:
        return CatalogCheck(CatalogVerdict.UNVERIFIED, f"{catalog} could not be read ({lookup.detail or 'no detail'})")
    if not lookup.listed:
        return CatalogCheck(CatalogVerdict.MODEL_NOT_LISTED, f"{catalog} does not list '{model}'")
    if lookup.training is True:
        return CatalogCheck(
            CatalogVerdict.TRAINS_ON_REQUESTS,
            f"{catalog} marks '{model}' as a model that may train on requests, and Publishers Weekly text is "
            "sent on this backend; pin a model the catalog marks as not training",
        )
    if lookup.efforts is not None and effort not in lookup.efforts:
        listed = ", ".join(f"'{name}'" for name in lookup.efforts) or "none"
        return CatalogCheck(
            CatalogVerdict.EFFORT_NOT_LISTED, f"{catalog} lists the efforts {listed} for '{model}', not '{effort}'"
        )
    if lookup.efforts is None:
        return CatalogCheck(CatalogVerdict.UNVERIFIED, f"the {catalog} entry of '{model}' lists no efforts")
    if lookup.training is None:
        return CatalogCheck(
            CatalogVerdict.UNVERIFIED,
            f"the {catalog} entry of '{model}' does not say whether the model trains on requests",
        )
    return CatalogCheck(CatalogVerdict.VERIFIED)


def read_opencode_catalog(model: str, *, timeout: float = 30.0) -> CatalogLookup:
    """Read *model*'s entry from the free OpenCode Go catalog."""
    return OpenCodeGoClient().catalog_entry(model, timeout=timeout)


class OpenCodeGoClient(ClaudeApiClient):
    """The OpenCode Go backend (Issue #1065): the Claude API client, sent to OpenCode Go.

    The transport, deadline, retries, abort and answer reading are the
    Claude client's.  Here the key comes from ``~/.config/autoscout/opencode.env``,
    every request names the client and its conversation, the effort is not
    checked before sending (the gateway accepts any value; Stage 0 checks the
    pin against the catalog), and PW and PM text is sent: the operator allowed
    both on this route on 2026-11-25.
    """

    backend = OPENCODE_GO_BACKEND
    _host = OPENCODE_GO_HOST
    _path = OPENCODE_GO_PATH
    _efforts = None
    _refuses_pw_and_pm_text = False
    _unavailable_markers = _OPENCODE_UNAVAILABLE_MARKERS

    def _read_key(self) -> tuple[str | None, str]:
        return read_opencode_key(OPENCODE_KEY_FILE if self._key_file is None else self._key_file)

    def _headers(self, key: str, body: dict[str, Any]) -> dict[str, str]:
        return {
            "x-api-key": key,
            "anthropic-version": CLAUDE_API_VERSION,
            "content-type": "application/json",
            "User-Agent": OPENCODE_USER_AGENT,
            OPENCODE_SESSION_HEADER: opencode_session(body),
        }

    def catalog_entry(self, model: str, *, timeout: float) -> CatalogLookup:
        """Return what the free model catalog lists for *model*, read within *timeout* seconds."""
        key, reason = self._read_key()
        if key is None:
            return CatalogLookup(readable=False, detail=reason)
        deadline = self._monotonic() + max(0.0, float(timeout))
        headers = {"Authorization": f"Bearer {key}", "User-Agent": OPENCODE_USER_AGENT}
        outcome = self._send(None, headers, deadline, method="GET", path=OPENCODE_GO_MODELS_PATH)
        if isinstance(outcome, ModelCallResult):
            return CatalogLookup(readable=False, detail=outcome.stderr or outcome.status.value)
        if isinstance(outcome, _ConnectionFailed):
            return CatalogLookup(readable=False, detail=f"connection failed: {outcome.error_class}")
        status, _retry_after, data = outcome
        if status != 200:
            return CatalogLookup(readable=False, detail=f"the catalog answered HTTP {status}")
        if len(data) > CLAUDE_MAX_RESPONSE_BYTES:
            return CatalogLookup(readable=False, detail="the catalog is too large")
        try:
            document = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return CatalogLookup(readable=False, detail="the catalog is not JSON")
        return _catalog_lookup(document, model)


def opencode_session(body: dict[str, Any]) -> str:
    """Return the session value of the conversation *body* belongs to.

    It is derived from the conversation's first user message and the model,
    so a follow-up, which resends that message first, and a retry carry the
    value of the first request, and another conversation gets its own.
    """
    messages = body.get("messages")
    first = messages[0] if isinstance(messages, list) and messages else None
    seed = json.dumps({"message": first, "model": body.get("model")}, ensure_ascii=False, sort_keys=True)
    return "autoscout-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:32]


def _catalog_lookup(document: Any, model: str) -> CatalogLookup:
    """Read one model's entry from the catalog: ``{"data": [...]}`` or a bare list."""
    entries = document.get("data") if isinstance(document, dict) else document
    if not isinstance(entries, list):
        return CatalogLookup(readable=False, detail="the catalog has an unexpected shape")
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("id") != model:
            continue
        capabilities = entry.get("capabilities")
        reasoning = capabilities.get("reasoning") if isinstance(capabilities, dict) else None
        efforts: tuple[str, ...] | None = None
        if isinstance(reasoning, dict):
            listed = reasoning.get("effort")
            if isinstance(listed, list) and all(isinstance(effort, str) for effort in listed):
                efforts = tuple(effort[:32] for effort in listed)
            elif reasoning.get("supported") is False:
                efforts = ()
        go = entry.get("go")
        training = go.get("training") if isinstance(go, dict) else None
        return CatalogLookup(
            readable=True, listed=True, efforts=efforts, training=training if isinstance(training, bool) else None
        )
    return CatalogLookup(readable=True, listed=False)


def _strings(value: Any) -> Iterator[str]:
    """Yield every string in a JSON-shaped value, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, item in value.items():
            yield str(name)
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)


def _refused(failure: ModelFailure, detail: str) -> ModelCallResult:
    return ModelCallResult(ModelCallStatus.REFUSED, stderr=detail, failure=failure)


class _DeadlinePassed(Exception):
    """The call's deadline passed between two steps of the request."""


@dataclass(frozen=True)
class _ConnectionFailed:
    """One request attempt lost its connection; only the exception's class is kept."""

    error_class: str


def _start_watchdog(seconds: float, action: Callable[[], None]) -> threading.Timer:
    timer = threading.Timer(max(0.0, seconds), action)
    timer.daemon = True
    timer.start()
    return timer


class _ActiveCall:
    """One running request and everything that can wake a thread blocked on it."""

    def __init__(self, connection: Any) -> None:
        self.connection = connection
        self.sock: Any = None
        self.response: Any = None
        self.expired = False

    def expire(self) -> None:
        """The deadline passed: mark the call timed out and wake whatever read it is blocked in."""
        self.expired = True
        self.interrupt()

    def sockets(self) -> list[Any]:
        found = [self.sock, getattr(self.connection, "sock", None)]
        return [sock for index, sock in enumerate(found) if sock is not None and sock not in found[:index]]

    def interrupt(self) -> None:
        """Shut the socket down, wherever it now lives, so a blocked read returns."""
        for sock in self.sockets():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except (OSError, AttributeError):
                pass
        self.close()

    def close(self) -> None:
        for closable in (self.response, self.connection, self.sock):
            try:
                if closable is not None:
                    closable.close()
            except Exception:
                pass


def _declared_length(response: Any) -> int | None:
    """Return the body length the response's ``content-length`` header declares, or ``None``."""
    getheader = getattr(response, "getheader", None)
    value = getheader("content-length") if callable(getheader) else None
    try:
        length = int(str(value).strip()) if value is not None else None
    except ValueError:
        return None
    return length if length is not None and length >= 0 else None


def _scrub(text: str, key: str) -> str:
    """Remove the exact key, then any other recognisable credential, from upstream text."""
    if key:
        text = text.replace(key, "[redacted]")
    return redact_secrets(text)


def _user_content(request: ModelRequest) -> list[dict[str, str]]:
    """Return the input files and the prompt of *request* as text blocks."""
    blocks: list[dict[str, str]] = []
    for name in request.input_files:
        if not _FILE_NAME_SHAPE.match(name) or ".." in name or request.working_dir is None:
            raise _Refusal(
                ModelFailure.UNSUPPORTED_REQUEST, "an input file is not a plain name in the working directory"
            )
        try:
            content = (Path(request.working_dir) / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, f"input file {name} is unreadable") from exc
        blocks.append({"type": "text", "text": f'<file name="{name}">\n{content}\n</file>'})
    blocks.append({"type": "text", "text": request.prompt})
    return blocks


def _messages(request: ModelRequest) -> list[dict[str, Any]]:
    """Return the conversation: every earlier exchange resent, then this request."""
    messages: list[dict[str, Any]] = []
    if request.follows is not None:
        messages += _messages(request.follows.request)
        messages.append({"role": "assistant", "content": [{"type": "text", "text": request.follows.answer}]})
    messages.append({"role": "user", "content": _user_content(request)})
    return messages


def _retry_after(value: Any) -> float | None:
    try:
        seconds = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return seconds if seconds >= 0 else None


def _retry_wait(retry_after: float | None, retries: int) -> float:
    if retry_after is not None:
        return retry_after
    return float(CLAUDE_RETRY_BACKOFF_SECONDS * 2 ** min(retries, 8))


def _classify_error(
    status: int,
    retry_after: float | None,
    data: bytes,
    key: str = "",
    unavailable_markers: tuple[str, ...] = (),
) -> tuple[ModelFailure, str, bool]:
    """Return the failure, a bounded diagnostic and whether a retry may help."""
    error_type = ""
    message = ""
    error_code = ""
    try:
        body = json.loads(data[:65536].decode("utf-8", errors="replace"))
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            error_type = str(error.get("type") or "")[:64]
            message = str(error.get("message") or "")
            details = error.get("details")
            if isinstance(details, dict):
                error_code = str(details.get("error_code") or "")[:64]
    except (ValueError, AttributeError):
        pass
    # The exact key is removed before the text is cut, so no fragment of it survives.
    detail = _scrub(f"HTTP {status} {error_type}: {' '.join(message.split())}".strip(), key)[:_DIAGNOSTIC_LIMIT]
    if status in (401, 403):
        return ModelFailure.KEY_REJECTED, detail, False
    if status == 402:
        return ModelFailure.USAGE_LIMIT, detail, False
    if status == 404:
        return ModelFailure.MODEL_UNAVAILABLE, detail, False
    if status == 429:
        # The spend cap comes without retry-after, and retries fail until access resumes.
        spend_cap = error_code == _SPEND_CAP_CODE or retry_after is None
        return ModelFailure.USAGE_LIMIT, detail, not spend_cap
    if status in _RETRYABLE_STATUSES:
        return ModelFailure.SERVICE_ERROR, detail, True
    if status == 400 and any(marker in message.casefold() for marker in unavailable_markers):
        return ModelFailure.MODEL_UNAVAILABLE, detail, False
    if status == 400 and "credit balance" in message.casefold():
        # Exhausted credit also comes as a 400 ("Your credit balance is too low ...").
        return ModelFailure.USAGE_LIMIT, detail, False
    if status in (400, 413, 422):
        return ModelFailure.BAD_REQUEST, detail, False
    return ModelFailure.SERVICE_ERROR, detail, False


def _usage(value: Any) -> ModelUsage | None:
    if not isinstance(value, dict):
        return None

    def count(name: str) -> int:
        raw = value.get(name)
        return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else 0

    # OpenCode Go adds what the call cost, in US dollars.
    opencode = value.get("opencode")

    def amount(name: str) -> float | None:
        raw = opencode.get(name) if isinstance(opencode, dict) else None
        if not isinstance(raw, int | float) or isinstance(raw, bool):
            return None
        try:
            # A JSON integer too large for a float is as unusable as any other bad value.
            cost = float(raw)
        except OverflowError:
            return None
        return cost if math.isfinite(cost) and cost >= 0 else None

    return ModelUsage(
        count("input_tokens"),
        count("output_tokens"),
        count("cache_read_input_tokens"),
        count("cache_creation_input_tokens"),
        list_cost_usd=amount("list_cost"),
        allowance_usd=amount("allowance"),
    )


# -- OpenCode CLI (Issue #1065) ------------------------------------------------
# ``opencode run`` with a model on the operator's OpenCode Go subscription and
# OpenCode's own ``websearch`` tool (Exa).  Description adjudication is the
# one stage that runs on it.  Page fetching is never allowed: OpenCode 2.4.2
# forces loopback into NO_PROXY at startup, so a fetch of a ``localhost``
# URL (in any spelling the permission matcher does not recognise) would
# bypass the egress proxy and reach the server's loopback services.

OPENCODE_CLI_NAME = "opencode"
# Where the OpenCode installer puts the binary; used when it is not on PATH.
OPENCODE_CLI_FALLBACK = Path.home() / ".opencode" / "bin" / "opencode"
# AutoScout's own copy of a verified binary (#1432), looked for first.  Nobody
# starts it by hand, so it never replaces itself with a newer version the way
# the operator's binary can (#1431).
OPENCODE_CLI_AUTOSCOUT_COPY = Path.home() / ".local" / "share" / "autoscout" / "opencode" / "opencode"
OPENCODE_CLI_AUTOSCOUT_COPY_DISPLAY = "~/.local/share/autoscout/opencode/opencode"
# The class of binary found, for evidence that must not carry a local path.
OPENCODE_CLI_FOUND_AUTOSCOUT_COPY = "autoscout_copy"
OPENCODE_CLI_FOUND_ON_PATH = "path"
OPENCODE_CLI_FOUND_INSTALLER = "installer"
# The OpenCode provider the pinned model is served by.
OPENCODE_CLI_PROVIDER = "opencode-go"
OPENCODE_CLI_CONFIG_NAME = "opencode.jsonc"
# OpenCode's websearch tool calls Exa with this key, billed per search to the operator.
EXA_KEY_NAME = "EXA_API_KEY"
EXA_KEY_FILE = Path.home() / ".config" / "autoscout" / "exa.env"
EXA_KEY_FILE_DISPLAY = "~/.config/autoscout/exa.env"
# The OpenCode versions the call's isolation was verified on: it depends on
# their internals (PWD as the session directory, the load order of
# OPENCODE_CONFIG_CONTENT, the ``build`` agent, the refusal wording and the
# event shape).  Add a version only after re-running the live checks in
# docs/weekly-runtime-budget.md against it.
OPENCODE_CLI_VERIFIED_VERSIONS = ("2.4.2",)
_OPENCODE_VERSION_SHAPE = re.compile(r"\bv?(\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?)\b")
_OPENCODE_VERSION_TIMEOUT_SECONDS = 10.0
# Each binary's version, read once per process.
_OPENCODE_VERSIONS: dict[str, str] = {}
_OPENCODE_VERSIONS_LOCK = threading.Lock()

# The web searches the adjudication prompt allows the model in one call.
# Without a stated budget the model searched until the cap cut it off: 17 of
# 63 books in the like-for-like test of #1065.
OPENCODE_CLI_WEB_SEARCH_BUDGET = 8
# The per-call hard stop on web searches, a backstop for a model that ignores
# the budget; the call is stopped at the first search over it.
OPENCODE_CLI_MAX_WEB_SEARCHES = 12
# How much of the event stream one call may print, and how much stderr is kept.
OPENCODE_CLI_MAX_STDOUT_BYTES = 8 * 1024 * 1024
OPENCODE_CLI_STDERR_KEPT_BYTES = 64 * 1024
# The prompt is one argument; Linux refuses a single argument over 128 KiB.
OPENCODE_CLI_MAX_PROMPT_BYTES = 120_000
_OPENCODE_CLI_STDERR_JOIN_SECONDS = 5.0
_OPENCODE_CONFIG_SCHEMA = "https://opencode.ai/config.json"
_SCHEMA_INSTRUCTION = "Answer with one JSON object only, no other text, matching this JSON schema:"

# OpenCode 2.4.2's default primary agent (``Vd.make("build")``); the call
# names it with ``--agent`` and repeats its rules under it.
OPENCODE_CLI_AGENT = "build"


def opencode_cli_config(*, web_search: bool) -> dict[str, Any]:
    """Return the ``opencode.jsonc`` of one call.

    Everything is denied; with *web_search* the ``websearch`` tool alone is
    allowed (the last matching rule wins).  ``webfetch`` is never allowed: no
    tool the model has takes a URL.  OpenCode adds every config's top-level rules to each agent,
    then each config's ``agents.<name>.permissions``, so the same rules are
    repeated under the agent the call runs: they are the last rules added.
    """
    rules: list[dict[str, str]] = [{"action": "*", "resource": "*", "effect": "deny"}]
    if web_search:
        rules.append({"action": "websearch", "resource": "*", "effect": "allow"})
    return {
        "$schema": _OPENCODE_CONFIG_SCHEMA,
        "websearch": {"provider": "exa"},
        "permissions": rules,
        "agents": {OPENCODE_CLI_AGENT: {"permissions": [dict(rule) for rule in rules]}},
    }


# What the child inherits from the run's environment; everything else, such
# as the notification settings the run unit loads, stays out.  Every XDG_*
# variable but the config ones is inherited too: OpenCode keeps its login
# under the data directory (XDG_DATA_HOME, else ~/.local/share/opencode).
_OPENCODE_INHERITED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "TMPDIR")
_OPENCODE_CONFIG_HOME = "opencode-config-home"


def opencode_cli_environment(
    directory: Path, config: dict[str, Any], exa_key: str, proxy_url: str = ""
) -> dict[str, str]:
    """Return the child's whole environment for a call in *directory*.

    Facts from the OpenCode 2.4.2 bundle:

    - The session directory is read from ``PWD``, not the working directory.
    - The global config directory is ``OPENCODE_CONFIG_DIR``, else
      ``$XDG_CONFIG_HOME/opencode``; both point into an empty directory of
      the call, so no global config, agent file or ``default_agent`` of the
      operator's applies.  The login is read from the data directory.
    - ``OPENCODE_DISABLE_PROJECT_CONFIG`` and ``OPENCODE_DISABLE_CLAUDE_CODE``
      (``"1"`` or ``"true"``) turn off project configs and ``.claude`` files.
    - ``OPENCODE_CONFIG_CONTENT`` is a config document of its own, loaded
      after the global and project ones.

    With *proxy_url* OpenCode's own traffic (the model and Exa) goes through
    the egress proxy (:mod:`autoscout.egress_proxy`): OpenCode honours
    ``HTTPS_PROXY`` and ``HTTP_PROXY`` (verified on the run server).
    ``NO_PROXY`` is set empty, but OpenCode 2.4.2 adds ``127.0.0.1``,
    ``localhost`` and ``::1`` to it at startup, so the proxy never sees a
    request to loopback.  That does not matter here because the model has no
    tool that takes a URL.
    """
    config_home = directory / _OPENCODE_CONFIG_HOME
    (config_home / "opencode").mkdir(parents=True, exist_ok=True)
    environment = {name: os.environ[name] for name in _OPENCODE_INHERITED_ENV if name in os.environ}
    environment.update(
        {
            name: value
            for name, value in os.environ.items()
            if name.startswith("XDG_") and not name.startswith("XDG_CONFIG")
        }
    )
    environment.update(
        {
            "PWD": str(directory),
            "XDG_CONFIG_HOME": str(config_home),
            "OPENCODE_CONFIG_DIR": str(config_home / "opencode"),
            "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
            "OPENCODE_DISABLE_CLAUDE_CODE": "1",
            "OPENCODE_CONFIG_CONTENT": json.dumps(config),
            # 2.4.2 skips its update check for "1" or "true", so the binary
            # cannot replace itself with an unverified version.
            "OPENCODE_DISABLE_AUTOUPDATE": "1",
        }
    )
    if proxy_url:
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"):
            environment[name] = proxy_url
        environment["NO_PROXY"] = ""
        environment["no_proxy"] = ""
    if exa_key:
        environment[EXA_KEY_NAME] = exa_key
    return environment


def read_exa_key(path: Path | None = None) -> tuple[str | None, str]:
    """Return the Exa key as :func:`read_claude_key` returns the Claude one."""
    return _read_key_file(EXA_KEY_FILE if path is None else Path(path), EXA_KEY_FILE_DISPLAY, EXA_KEY_NAME)


def _executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def opencode_cli_found() -> tuple[str | None, str]:
    """Return the ``opencode`` binary and its class, or ``(None, "")``.

    AutoScout's own copy comes first, then the one on PATH, then the installer's.
    """
    copy = Path(OPENCODE_CLI_AUTOSCOUT_COPY)
    if _executable_file(copy):
        return str(copy), OPENCODE_CLI_FOUND_AUTOSCOUT_COPY
    found = shutil.which(OPENCODE_CLI_NAME)
    if found:
        return found, OPENCODE_CLI_FOUND_ON_PATH
    fallback = Path(OPENCODE_CLI_FALLBACK)
    if _executable_file(fallback):
        return str(fallback), OPENCODE_CLI_FOUND_INSTALLER
    return None, ""


def opencode_cli_binary() -> str | None:
    """Return the ``opencode`` binary as :func:`opencode_cli_found` finds it, else ``None``."""
    return opencode_cli_found()[0]


def opencode_cli_version_number(output: str) -> str:
    """Return the version ``opencode --version`` printed (``opencode v2.4.2`` gives ``2.4.2``), or ``""``."""
    match = _OPENCODE_VERSION_SHAPE.search(str(output or ""))
    return match.group(1) if match else ""


def opencode_cli_version(binary: str) -> str:
    """Return *binary*'s version, read once per process; ``""`` when it cannot be read."""
    with _OPENCODE_VERSIONS_LOCK:
        if binary in _OPENCODE_VERSIONS:
            return _OPENCODE_VERSIONS[binary]
    try:
        completed = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
            timeout=_OPENCODE_VERSION_TIMEOUT_SECONDS,
        )
        version = opencode_cli_version_number(completed.stdout) if completed.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        version = ""
    if version:
        with _OPENCODE_VERSIONS_LOCK:
            _OPENCODE_VERSIONS[binary] = version
    return version


def opencode_cli_prompt(request: ModelRequest) -> str:
    """Return the one message the model gets: the input files, the task, then the schema.

    The files are embedded as the API backends send them, so the model never
    has to read the working directory.  Raises ``_Refusal`` on an input file
    or schema that cannot be read.
    """
    parts = [block["text"] for block in _user_content(request)]
    if request.input_files:
        parts.insert(0, _FILES_INLINE)
    if request.output_schema_path is not None:
        try:
            schema = json.loads(Path(request.output_schema_path).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, "the output schema is unreadable") from exc
        parts.append(f"{_SCHEMA_INSTRUCTION}\n{json.dumps(schema, ensure_ascii=False)}")
    return "\n\n".join(parts)


def first_json_object(text: str) -> dict[str, Any] | None:
    """Return the first complete top-level JSON object in *text*, or ``None``.

    Prose before it and a Markdown fence around it are skipped.
    """
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            value = None
        if isinstance(value, dict):
            return value
        start = text.find("{", start + 1)
    return None


# OpenCode's error types (``error.type`` of an ``error`` event) by what they mean here.
_OPENCODE_CLI_ERROR_FAILURES = {
    "provider.go-limit": ModelFailure.USAGE_LIMIT,
    "provider.budget-limit": ModelFailure.USAGE_LIMIT,
    "provider.model-budget-limit": ModelFailure.USAGE_LIMIT,
    "provider.free-limit": ModelFailure.USAGE_LIMIT,
    "provider.quota": ModelFailure.USAGE_LIMIT,
    "provider.rate-limit": ModelFailure.USAGE_LIMIT,
    "provider.no-route": ModelFailure.MODEL_UNAVAILABLE,
    "provider.auth": ModelFailure.KEY_REJECTED,
    "provider.connect": ModelFailure.CONNECTION_FAILED,
    "provider.transport": ModelFailure.CONNECTION_FAILED,
    "provider.timeout": ModelFailure.CONNECTION_FAILED,
    "provider.invalid-request": ModelFailure.BAD_REQUEST,
    "provider.content-filter": ModelFailure.MODEL_REFUSED,
}
_OPENCODE_CLI_UNAVAILABLE_MARKERS = ("model unavailable", *_OPENCODE_UNAVAILABLE_MARKERS)
_OPENCODE_CLI_USAGE_MARKERS = ("quota exhausted", "limit reached")


def opencode_cli_failure(error_types: list[str], text: str) -> ModelFailure:
    """Return why an OpenCode CLI call failed, from its error events' types and its diagnostic text."""
    for error_type in error_types:
        failure = _OPENCODE_CLI_ERROR_FAILURES.get(error_type)
        if failure is not None:
            return failure
    lowered = str(text or "").casefold()
    if model_unavailable_in(text) or any(marker in lowered for marker in _OPENCODE_CLI_UNAVAILABLE_MARKERS):
        return ModelFailure.MODEL_UNAVAILABLE
    if usage_limit_in(text) or any(marker in lowered for marker in _OPENCODE_CLI_USAGE_MARKERS):
        return ModelFailure.USAGE_LIMIT
    if error_types:
        return ModelFailure.SERVICE_ERROR
    return ModelFailure.NONE


def _error_text(state: dict[str, Any]) -> str:
    """A tool state's error message: a string in 2.4.2's json output, an object elsewhere."""
    error = state.get("error")
    return str(_object(error).get("message") or "") if isinstance(error, dict) else str(error or "")


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _count(value: Any) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


_OPENCODE_WEB_TOOLS = ("websearch",)
# How OpenCode 2.4.2 words a tool call it refused before running it: an
# unavailable tool ("No tool named \"x\" is currently available. ..."), and
# Permission.BlockedError, whose message is its reason or "Permission denied:
# <permission>"; a policy's reason reads "Blocked by ...".
_OPENCODE_REFUSAL_PREFIXES = ('No tool named "', "Permission denied: ", "Blocked by ")


def opencode_refused_before_running(message: str) -> bool:
    """Return whether a tool's error message is OpenCode's own refusal, so the tool did not run."""
    text = str(message or "").strip()
    if text.startswith('No tool named "'):
        return "is currently available" in text
    return text.startswith(_OPENCODE_REFUSAL_PREFIXES[1:])


class _OpenCodeEvents:
    """What one call's JSON event stream said: the answer, the tools, the tokens and the errors.

    ``searches`` is every attempted search, which the cap bounds;
    ``completed_searches`` the searches that completed, which the usage
    ledger records, so a cancelled or refused call does not look like a paid
    Exa search.  A tool outside *allowed_tools* that ran sets ``disallowed``:
    the call's permissions were not applied.
    """

    def __init__(self, allowed_tools: tuple[str, ...] = _OPENCODE_WEB_TOOLS) -> None:
        self.allowed_tools = allowed_tools
        self.disallowed = ""
        # Disallowed tools the model asked for and OpenCode refused; nothing ran.
        self.refused_tools: list[str] = []
        self.texts: list[tuple[str, str]] = []
        self.searches: set[str] = set()
        self.completed_searches: set[str] = set()
        self.tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        self.cost: float | None = None
        self.error_types: list[str] = []
        self.error_messages: list[str] = []
        self.seen = False

    def read(self, line: bytes) -> None:
        try:
            event = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        self.seen = True
        kind = event.get("type")
        part = _object(event.get("part"))
        if kind == "text":
            self.texts.append((str(part.get("messageID") or ""), str(part.get("text") or "")))
        elif kind == "tool_use":
            self._tool(part, len(self.searches))
        elif kind == "step_finish":
            self._step(part)
        elif kind == "error":
            error = _object(event.get("error"))
            self.error_types.append(str(error.get("type") or "")[:64])
            data = _object(error.get("data"))
            self.error_messages.append(str(error.get("message") or data.get("message") or "")[:300])

    def _tool(self, part: dict[str, Any], seen: int) -> None:
        # One call may be reported more than once as its state changes; its id counts it once.
        # OpenCode 2.4.2 prints the call's id as ``part.id`` (beside ``partID``).
        call = str(part.get("id") or part.get("partID") or f"call-{seen}")
        tool = str(part.get("tool") or "")
        state = _object(part.get("state"))
        if tool not in self.allowed_tools:
            name = tool[:64] or "an unnamed tool"
            # ``opencode run --format json`` reports every state but
            # ``completed`` as ``error``, a tool that ran and failed included;
            # only OpenCode's own refusal means it did not run.
            if state.get("status") == "error" and opencode_refused_before_running(_error_text(state)):
                self.refused_tools.append(name)
            elif not self.disallowed:
                self.disallowed = name
            return
        self.searches.add(call)
        if state.get("status") == "completed":
            self.completed_searches.add(call)

    def _step(self, part: dict[str, Any]) -> None:
        tokens = _object(part.get("tokens"))
        cache = _object(tokens.get("cache"))
        self.tokens["input"] += _count(tokens.get("input"))
        # Reasoning is output the call paid for, as the Claude API counts thinking.
        self.tokens["output"] += _count(tokens.get("output")) + _count(tokens.get("reasoning"))
        self.tokens["cache_read"] += _count(cache.get("read"))
        self.tokens["cache_write"] += _count(cache.get("write"))
        cost = part.get("cost")
        if isinstance(cost, int | float) and not isinstance(cost, bool) and math.isfinite(cost) and cost >= 0:
            self.cost = round((self.cost or 0.0) + float(cost), 8)

    def stop_reason(self) -> tuple[ModelFailure, str]:
        """Why the call must stop now, or ``NONE`` and ``""``."""
        if self.disallowed:
            return ModelFailure.TOOL_NOT_ALLOWED, f"the model used the {self.disallowed!r} tool, which is not allowed"
        cap = self.over_cap()
        return (ModelFailure.TOOL_CAP_EXCEEDED, f"stopped after {cap}") if cap else (ModelFailure.NONE, "")

    def over_cap(self) -> str:
        if len(self.searches) > OPENCODE_CLI_MAX_WEB_SEARCHES:
            return f"more than {OPENCODE_CLI_MAX_WEB_SEARCHES} web searches"
        return ""

    def answer_text(self) -> str:
        """The text of the last assistant message that wrote any, its parts in order."""
        if not self.texts:
            return ""
        last = self.texts[-1][0]
        return "".join(text for message, text in self.texts if message == last)

    def usage(self) -> ModelUsage:
        return ModelUsage(
            self.tokens["input"],
            self.tokens["output"],
            self.tokens["cache_read"],
            self.tokens["cache_write"],
            list_cost_usd=self.cost,
            web_searches=len(self.completed_searches),
        )


@dataclass
class _OpenCodeProcessEnd:
    """How the process ended, read by :meth:`OpenCodeCliClient._supervise`."""

    returncode: int | None
    stderr: str
    timed_out: bool = False
    # Why the reader stopped the call: a tool that is not allowed, or a cap.
    stop_failure: ModelFailure = ModelFailure.NONE
    stopped: str = ""
    output_too_large: bool = False


class OpenCodeCliClient:
    """The OpenCode CLI backend (Issue #1065): ``opencode run`` with web search only.

    Each call runs in a directory holding its own ``opencode.jsonc`` that
    denies every tool but ``websearch`` (and that only for a request with
    ``web_search``); page fetching is never allowed.  The input files and the output schema are embedded in the
    message.  The Exa key is read from ``~/.config/autoscout/exa.env`` into
    the child's environment and never onto the command line.  The model is
    reached through OpenCode's own stored OpenCode Go login.  The child gets
    an allowlisted environment (:func:`opencode_cli_environment`) that keeps
    every config but the call's out, so OpenCode cannot fall back to its
    default permissions.  A tool other than the allowed ones has already run
    when OpenCode reports it; the rest of the call is then stopped
    (``tool_not_allowed``).

    OpenCode's own connections (the model and Exa) go through an egress proxy
    started for the call (:mod:`autoscout.egress_proxy`), which refuses any
    target that does not resolve to a public address.  It is a second layer:
    OpenCode exempts loopback from the proxy, and the model has no tool that
    takes a URL.

    ``binary``, ``exa_key_file``, ``popen`` and ``proxy_factory`` are the
    seams tests use; ``popen`` is called like :class:`subprocess.Popen`, and
    ``proxy_factory()`` returns an unstarted :class:`EgressProxy`.
    """

    backend = OPENCODE_CLI_BACKEND

    def __init__(
        self,
        *,
        binary: str | Path | None = None,
        exa_key_file: Path | None = None,
        popen: Callable[..., Any] | None = None,
        proxy_factory: Callable[[], EgressProxy] | None = None,
    ) -> None:
        self._binary = str(binary) if binary is not None else None
        self._exa_key_file = exa_key_file
        self._popen = popen if popen is not None else subprocess.Popen
        self._proxy_factory = proxy_factory if proxy_factory is not None else EgressProxy

    def command(self, binary: str, request: ModelRequest, prompt: str) -> list[str]:
        """Return the ``opencode run`` command line; *prompt* is its last argument."""
        model = f"{OPENCODE_CLI_PROVIDER}/{request.model}"
        if request.reasoning_effort:
            model += f"#{request.reasoning_effort}"
        return [
            binary,
            "run",
            "--standalone",
            "--archived",
            "--format",
            "json",
            "--agent",
            OPENCODE_CLI_AGENT,
            "-m",
            model,
            prompt,
        ]

    def run(
        self,
        request: ModelRequest,
        *,
        timeout: float,
        runner: Callable[..., Any] | None = None,
    ) -> ModelCallResult:
        """Run *request* to completion within *timeout* seconds.

        ``runner`` is the Codex subprocess seam and is not used here.
        """
        del runner
        return TapedModelCall(self.backend, request).result_of(lambda: self._run(request, timeout=timeout))

    def _run(self, request: ModelRequest, *, timeout: float) -> ModelCallResult:
        try:
            prompt = self._prompt(request)
        except _Refusal as refusal:
            return _refused(refusal.failure, refusal.detail)
        binary, binary_class = opencode_cli_found() if self._binary is None else (self._binary, "")
        if binary is None:
            missing = FileNotFoundError(
                f"{OPENCODE_CLI_NAME} is not at {OPENCODE_CLI_AUTOSCOUT_COPY_DISPLAY}, on PATH "
                f"or at {OPENCODE_CLI_FALLBACK}"
            )
            return ModelCallResult(
                ModelCallStatus.NOT_STARTED, stderr="the opencode CLI is not installed", spawn_error=missing
            )
        version = opencode_cli_version(binary)
        if version not in OPENCODE_CLI_VERIFIED_VERSIONS:
            verified = ", ".join(OPENCODE_CLI_VERIFIED_VERSIONS)
            which = f" ({binary_class})" if binary_class else ""
            return ModelCallResult(
                ModelCallStatus.NOT_STARTED,
                stderr=f"opencode{which} {version or 'of unknown version'} is not a verified version ({verified})",
                failure=ModelFailure.CLI_VERSION_UNVERIFIED,
            )
        key = ""
        if request.web_search:
            found, reason = read_exa_key(EXA_KEY_FILE if self._exa_key_file is None else self._exa_key_file)
            if found is None:
                return ModelCallResult(
                    ModelCallStatus.NOT_STARTED, stderr=reason, failure=ModelFailure.SEARCH_KEY_MISSING
                )
            key = found
        with _opencode_directory(request) as directory:
            config = opencode_cli_config(web_search=request.web_search)
            (directory / OPENCODE_CLI_CONFIG_NAME).write_text(json.dumps(config, indent=2), encoding="utf-8")
            # OpenCode takes its session directory from PWD, not from the
            # process's working directory, and ``cwd=`` leaves the caller's
            # PWD in place.  On the run server (2026-11-26) that made OpenCode
            # ignore this file and run with its default permissions: shell,
            # read, glob and execute allowed.  So PWD names the call's
            # directory, and the same config goes in through
            # OPENCODE_CONFIG_CONTENT, with project configs off and an empty
            # global config directory (opencode_cli_environment).
            command = self.command(binary, request, prompt)
            # One proxy per call, stopped with it: nothing outlives the call.
            proxy = self._proxy_factory()
            try:
                proxy.start()
            except (EgressProxyError, OSError) as exc:
                return ModelCallResult(
                    ModelCallStatus.NOT_STARTED,
                    stderr=f"the egress proxy could not start: {type(exc).__name__}",
                    failure=ModelFailure.EGRESS_PROXY_FAILED,
                )
            try:
                environment = opencode_cli_environment(directory, config, key, proxy.url)
                result = self._supervise(command, directory, environment, timeout, request, key)
            finally:
                proxy.stop()
            return _with_refusals(result, proxy.refusals)

    def _prompt(self, request: ModelRequest) -> str:
        if not request.model:
            raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, f"{self.backend} needs an explicit model")
        if request.resume_session_id or request.follows is not None:
            raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, f"{self.backend} does not continue an earlier call")
        prompt = opencode_cli_prompt(request)
        if prompt.startswith("-"):
            # The message is the last argument and must never read as a flag.
            raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, "the prompt starts with '-'")
        if len(prompt.encode("utf-8")) > OPENCODE_CLI_MAX_PROMPT_BYTES:
            raise _Refusal(ModelFailure.UNSUPPORTED_REQUEST, "the prompt is too large for one argument")
        return prompt

    def _supervise(
        self,
        command: list[str],
        directory: Path,
        environment: dict[str, str],
        timeout: float,
        request: ModelRequest,
        key: str,
    ) -> ModelCallResult:
        events = _OpenCodeEvents(_OPENCODE_WEB_TOOLS if request.web_search else ())
        try:
            process = self._popen(
                command,
                cwd=str(directory),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            return ModelCallResult(ModelCallStatus.NOT_STARTED, stderr=type(exc).__name__, spawn_error=exc)
        end = _watch_opencode(process, events, timeout)
        if events.seen:
            _record_usage(request, self.backend, request.model, events.usage())
        return _opencode_result(request, events, end, key)


def _with_refusals(result: ModelCallResult, refusals: list[str]) -> ModelCallResult:
    """Add the targets the proxy refused (host and reason only) to the call's diagnostics."""
    if not refusals:
        return result
    joined = " | ".join(refusals)[:_PROXY_DIAGNOSTIC_LIMIT]
    return replace(result, stderr=f"{result.stderr} | {joined}" if result.stderr else joined)


_PROXY_DIAGNOSTIC_LIMIT = 1_500


@contextmanager
def _opencode_directory(request: ModelRequest) -> Iterator[Path]:
    """The call's directory: an isolated request's working directory, else a new temporary one."""
    if request.isolated and request.working_dir is not None:
        yield Path(request.working_dir)
        return
    with tempfile.TemporaryDirectory(prefix="autoscout-opencode-") as temporary:
        yield Path(temporary)


def _kill_group(process: Any) -> None:
    """Kill the process and everything it started: it leads its own session."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.kill()
        except OSError:
            pass


def _watch_opencode(process: Any, events: _OpenCodeEvents, timeout: float) -> _OpenCodeProcessEnd:
    """Read the event stream until the process ends, the deadline passes, or a cap is crossed."""
    stderr_tail = bytearray()

    def read_stderr() -> None:
        for chunk in iter(lambda: process.stderr.read(4096), b""):
            stderr_tail.extend(chunk)
            del stderr_tail[:-OPENCODE_CLI_STDERR_KEPT_BYTES]

    stderr_thread = threading.Thread(target=read_stderr, daemon=True)
    stderr_thread.start()
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        _kill_group(process)

    watchdog = _start_watchdog(max(0.0, float(timeout)), expire)
    stop_failure, stopped = ModelFailure.NONE, ""
    too_large = False
    read = 0
    try:
        while True:
            line = process.stdout.readline(OPENCODE_CLI_MAX_STDOUT_BYTES + 1 - read)
            if not line:
                break
            read += len(line)
            if read > OPENCODE_CLI_MAX_STDOUT_BYTES:
                too_large = True
                _kill_group(process)
                break
            events.read(line)
            # A tool outside the allowed ones means the permissions were not
            # applied.  OpenCode prints a tool call only once it completed or
            # failed, so the tool has already run: this stops the rest of the
            # call.  The protection is the permissions and the address denies.
            stop_failure, stopped = events.stop_reason()
            if stopped:
                _kill_group(process)
                break
        returncode = process.wait()
    finally:
        watchdog.cancel()
        # Whatever stopped the reading, nothing of the call may outlive it.
        _kill_group(process)
    stderr_thread.join(_OPENCODE_CLI_STDERR_JOIN_SECONDS)
    return _OpenCodeProcessEnd(
        returncode=returncode,
        stderr=bytes(stderr_tail).decode("utf-8", errors="replace"),
        timed_out=expired.is_set(),
        stop_failure=stop_failure,
        stopped=stopped,
        output_too_large=too_large,
    )


def _opencode_result(
    request: ModelRequest, events: _OpenCodeEvents, end: _OpenCodeProcessEnd, key: str
) -> ModelCallResult:
    """Turn what the call printed and how it ended into one result."""
    usage = events.usage() if events.seen else None
    refused = [f"refused tool {name}" for name in events.refused_tools]
    diagnostic = _scrub(" | ".join([*refused, *filter(None, events.error_messages), end.stderr.strip()]), key)
    common: dict[str, Any] = {"returncode": end.returncode, "usage": usage}
    if end.stopped:
        # Before the timeout: a tool that is not allowed must be named even
        # when the deadline passed while the process was being stopped.
        return ModelCallResult(ModelCallStatus.EXIT_NONZERO, stderr=end.stopped, failure=end.stop_failure, **common)
    if end.timed_out:
        return ModelCallResult(ModelCallStatus.TIMEOUT, **common)
    if end.output_too_large:
        return ModelCallResult(
            ModelCallStatus.UNREADABLE_RESPONSE,
            stderr="the event stream was too large",
            failure=ModelFailure.OUTPUT_TRUNCATED,
            **common,
        )
    answer = first_json_object(events.answer_text())
    if end.returncode != 0 or (answer is None and events.error_types):
        failure = opencode_cli_failure(events.error_types, " ".join([*events.error_messages, end.stderr]))
        return ModelCallResult(
            ModelCallStatus.EXIT_NONZERO, stderr=diagnostic[:_DIAGNOSTIC_LIMIT], failure=failure, **common
        )
    if answer is None:
        return ModelCallResult(ModelCallStatus.UNREADABLE_RESPONSE, stderr="the answer has no JSON object", **common)
    text = json.dumps(answer, ensure_ascii=False)
    if key and key in text:
        return ModelCallResult(
            ModelCallStatus.UNREADABLE_RESPONSE,
            stderr="the answer contained the search key and was discarded",
            failure=ModelFailure.KEY_ECHOED,
            **common,
        )
    try:
        request.response_path.write_text(text, encoding="utf-8")
    except OSError:
        return ModelCallResult(ModelCallStatus.UNREADABLE_RESPONSE, stderr="the answer could not be written", **common)
    # A disallowed tool OpenCode refused stays visible in the diagnostics of an answered call too.
    return ModelCallResult(ModelCallStatus.ANSWERED, payload=answer, stderr=" | ".join(refused), **common)


# -- Usage ledger --------------------------------------------------------------


class ModelUsageLedger:
    """The token counts of every API call made while it was open.

    The totals carry the cost fields, and the web search count, only once a
    call has reported them.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: list[dict[str, Any]] = []
        self._totals: dict[str, int | float] = {
            "calls": 0,
            "input": 0,
            "output": 0,
            "cache_read_input": 0,
            "cache_creation_input": 0,
        }

    def record(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._pending.append(dict(entry))
            self._totals["calls"] += 1
            for name in ("input", "output", "cache_read_input", "cache_creation_input"):
                self._totals[name] += int(entry.get(name, 0))
            for name in _COST_FIELDS:
                if name in entry:
                    # Rounded so the sum of many small amounts reads as dollars, not float noise.
                    self._totals[name] = round(self._totals.get(name, 0.0) + float(entry[name]), 8)
            for name in _TOOL_COUNT_FIELDS:
                if name in entry:
                    self._totals[name] = int(self._totals.get(name, 0)) + int(entry[name])

    def drain(self) -> list[dict[str, Any]]:
        """Return the calls recorded since the last drain, oldest first."""
        with self._lock:
            pending, self._pending = self._pending, []
        return pending

    def totals(self) -> dict[str, int | float]:
        with self._lock:
            return dict(self._totals)


_LEDGERS: list[ModelUsageLedger] = []
_LEDGERS_LOCK = threading.Lock()


@contextmanager
def recording_model_usage() -> Iterator[ModelUsageLedger]:
    """Open a ledger that every API call of this process records into until it closes."""
    ledger = ModelUsageLedger()
    with _LEDGERS_LOCK:
        _LEDGERS.append(ledger)
    try:
        yield ledger
    finally:
        with _LEDGERS_LOCK:
            _LEDGERS.remove(ledger)


def _record_usage(request: ModelRequest, backend: str, model: str, usage: ModelUsage) -> None:
    entry = {
        "purpose": request.purpose or "unnamed",
        "backend": backend,
        "model": model,
        **({"subject": request.subject} if request.subject else {}),
        **usage.as_record(),
    }
    with _LEDGERS_LOCK:
        ledgers = list(_LEDGERS)
    for ledger in ledgers:
        ledger.record(entry)


# -- Run Tape --------------------------------------------------------------------


class ModelCallRecorder(Protocol):
    """What a Run Tape recorder (#1362) offers the model client; neither method may raise."""

    def save_model_call(
        self,
        question: dict[str, Any],
        answer: dict[str, Any],
        *,
        purpose: str,
        sent_at: datetime,
        seconds: float,
    ) -> None: ...

    def lost_model_call(self) -> None: ...


_RECORDERS: list[ModelCallRecorder] = []
_RECORDERS_LOCK = threading.Lock()


@contextmanager
def recording_model_calls(recorder: ModelCallRecorder) -> Iterator[ModelCallRecorder]:
    """Report every model call of this process to *recorder* until the block ends."""
    with _RECORDERS_LOCK:
        _RECORDERS.append(recorder)
    try:
        yield recorder
    finally:
        with _RECORDERS_LOCK:
            _RECORDERS.remove(recorder)


class ModelCallResponder(Protocol):
    """What a Night Replay (#1363) offers the model client: the recorded answer to a question.

    ``answer_model_call`` returns the answer as :func:`model_call_answer`
    described it, or raises to end the replay (a Tape Miss); a call it
    answers never runs.
    """

    def answer_model_call(self, question: dict[str, Any], *, purpose: str) -> dict[str, Any]: ...


_RESPONDERS: list[ModelCallResponder] = []


@contextmanager
def answering_model_calls(responder: ModelCallResponder) -> Iterator[ModelCallResponder]:
    """Answer every model call of this process from *responder* until the block ends; no call runs."""
    with _RECORDERS_LOCK:
        if _RESPONDERS:
            raise RuntimeError("the model calls of this process are already answered by a replay")
        _RESPONDERS.append(responder)
    try:
        yield responder
    finally:
        with _RECORDERS_LOCK:
            _RESPONDERS.remove(responder)


def model_call_question(backend: str, request: ModelRequest) -> dict[str, Any]:
    """The question a model call asks, as a Run Tape keeps it: everything of *request* that shapes the answer.

    The input files and the output schema are kept as digests of their
    content. Where the call ran (its working directory and response file) is
    kept apart under ``local``; ``purpose`` and ``subject`` change no answer
    and are not part of it.
    """
    working_dir = Path(request.working_dir) if request.working_dir is not None else None
    return {
        "backend": backend,
        "model": request.model,
        "reasoning_effort": request.reasoning_effort,
        "prompt": request.prompt,
        "input_files": [
            {"name": name, "sha256": _content_digest(working_dir / name if working_dir is not None else Path(name))}
            for name in request.input_files
        ],
        "output_schema_sha256": (
            _content_digest(Path(request.output_schema_path)) if request.output_schema_path is not None else ""
        ),
        "web_search": request.web_search,
        "isolated": request.isolated,
        "disabled_features": list(request.disabled_features),
        "resume_session_id": request.resume_session_id,
        "max_output_tokens": request.max_output_tokens,
        "follows": (
            None
            if request.follows is None
            else {"request": model_call_question(backend, request.follows.request), "answer": request.follows.answer}
        ),
        "local": {
            "working_dir": str(working_dir) if working_dir is not None else "",
            "response_path": str(request.response_path),
            "output_schema_path": str(request.output_schema_path) if request.output_schema_path is not None else "",
        },
    }


def model_call_answer(result: ModelCallResult, response: bytes | None) -> dict[str, Any]:
    """Everything a caller of ``run`` can observe of *result*, and the *response* file's content (``None``: no file).

    A start failure is kept as a recorded failure (#1365), so a replay raises
    it again as the same exception.
    """
    return {
        "status": result.status.value,
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "payload": result.payload,
        "spawn_error": None if result.spawn_error is None else _start_failure_record(result.spawn_error),
        "failure": result.failure.value,
        "usage": None if result.usage is None else asdict(result.usage),
        "served_model": result.served_model,
        "response_file": _file_content(response),
    }


def model_call_raised(exc: BaseException, response: bytes | None) -> dict[str, Any]:
    """The answer of a call that raised *exc* instead of ending with a result (#1365); raises if it cannot be kept."""
    from autoscout.recorded_failure import failure_record

    return {"raised": failure_record(exc), "response_file": _file_content(response)}


def model_call_result(answer: dict[str, Any]) -> ModelCallResult:
    """The result *answer* describes: what a call replayed from a Run Tape returns to its caller (#1363).

    A call that raised on the night (#1365) raises the same failure here.
    """
    from autoscout.recorded_failure import raised_again

    if "raised" in answer:
        raise raised_again(answer["raised"])
    usage = answer.get("usage")
    spawn_error = answer.get("spawn_error")
    error = raised_again(spawn_error) if isinstance(spawn_error, dict) else None
    return ModelCallResult(
        status=ModelCallStatus(answer["status"]),
        returncode=answer.get("returncode"),
        stdout=str(answer.get("stdout") or ""),
        stderr=str(answer.get("stderr") or ""),
        payload=answer.get("payload"),
        spawn_error=error if isinstance(error, OSError) else None,
        failure=ModelFailure(answer.get("failure") or ""),
        usage=None if usage is None else ModelUsage(**usage),
        served_model=str(answer.get("served_model") or ""),
    )


def _start_failure_record(error: OSError) -> dict[str, Any]:
    """A start failure as a recorded failure; one that is not recordable as it was keeps its class, number and text."""
    from autoscout.recorded_failure import UnrecordableFailure
    from autoscout.recorded_failure import failure_record

    try:
        return failure_record(error)
    except UnrecordableFailure:
        kind = type(error) if type(error).__module__ == "builtins" else OSError
        plain = kind(error.errno, error.strerror) if error.errno is not None else kind(*error.args[:1])
        return failure_record(plain)


def _replay_response_file(path: Path, recorded: Any) -> None:
    """Leave at *path* the response file the recorded call left, or none where it left none."""
    if recorded is None:
        path.unlink(missing_ok=True)
    elif "base64" in recorded:
        path.write_bytes(base64.b64decode(recorded["base64"]))
    else:
        path.write_bytes(str(recorded["text"]).encode("utf-8"))


def _content_digest(path: Path) -> str:
    """The SHA-256 of *path*'s content; ``""`` when it cannot be read."""
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_READ_CHUNK_BYTES), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _file_content(content: bytes | None) -> dict[str, str] | None:
    if content is None:
        return None
    try:
        return {"text": content.decode("utf-8")}
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(content).decode("ascii")}


class TapedModelCall:
    """One model call, recorded with its answer and timing into every open recorder (#1362).

    Made just before the call is sent and finished with its result. With no
    recorder open it does nothing at all, and nothing a recorder does can
    reach the caller: every recorder failure is swallowed here or reported to
    the recorder as a lost call.
    """

    def __init__(self, backend: str, request: ModelRequest) -> None:
        with _RECORDERS_LOCK:
            self._recorders = tuple(_RECORDERS)
            self._responder = _RESPONDERS[0] if _RESPONDERS else None
        self._backend = backend
        self._request = request
        self._question: dict[str, Any] | None = None
        # What the night's supervisor observed of the call, once a replay answered it (#1365).
        self.replayed_supervision: dict[str, Any] | None = None
        if not self._recorders:
            return
        try:
            # Read before the call: the input files are its input, not what it leaves.
            self._question = model_call_question(backend, request)
        except Exception:
            self._question = None
        # On the run's clock, so a test night recorded on a virtual clock keeps its times (#1369).
        self._sent_at = elapsed_time.utc_now()
        self._started = elapsed_time.monotonic()

    @property
    def active(self) -> bool:
        """Whether any recorder was open when the call was made."""
        return bool(self._recorders)

    def replayed(self) -> ModelCallResult | None:
        """The recorded result while a Night Replay answers model calls (#1363); ``None`` when none does.

        The response file the recorded call left is written where this call
        would leave it, and the usage it reported goes to the open ledgers. A
        question the replay has no answer for raises from its responder: the
        call is never run.
        """
        if self._responder is None:
            return None
        request = self._request
        answer = self._responder.answer_model_call(
            model_call_question(self._backend, request), purpose=request.purpose or "unnamed"
        )
        supervision = answer.get("supervision")
        self.replayed_supervision = dict(supervision) if isinstance(supervision, dict) else None
        _replay_response_file(Path(request.response_path), answer.get("response_file"))
        result = model_call_result(answer)
        if result.usage is not None:
            _record_usage(request, self._backend, result.served_model or request.model, result.usage)
        return result

    def result_of(self, call: Callable[[], ModelCallResult]) -> ModelCallResult:
        """Run *call* and record its result; a call that raises is reported as lost and raises on unchanged.

        While a Night Replay answers model calls, *call* is not run and the
        recorded result is returned instead (:meth:`replayed`).
        """
        replayed = self.replayed()
        if replayed is not None:
            return replayed
        try:
            result = call()
        except BaseException as exc:
            self.raised(exc)
            raise
        self.finish(result)
        return result

    def lost(self) -> None:
        """Report the call as not recorded to every recorder that was open: it ended without an answer to record."""
        for recorder in self._recorders:
            try:
                recorder.lost_model_call()
            except Exception:
                pass

    def raised(self, exc: BaseException) -> None:
        """Record that the call raised *exc* (#1365); one that would not come back as the same failure is lost."""
        self._save(lambda response: model_call_raised(exc, response))

    def finish(self, result: ModelCallResult, *, supervision: dict[str, Any] | None = None) -> None:
        """Record *result*, and the response file the call left, into every recorder that was open.

        *supervision* is what a caller that supervised the process itself
        observed of the call (#1365), kept with the answer and handed back by
        :attr:`replayed_supervision` in a replay.
        """

        def answer_of(response: bytes | None) -> dict[str, Any]:
            answer = model_call_answer(result, response)
            if supervision is not None:
                answer["supervision"] = supervision
            return answer

        self._save(answer_of)

    def _save(self, answer_of: Callable[[bytes | None], dict[str, Any]]) -> None:
        if not self._recorders:
            return
        seconds = max(0.0, elapsed_time.monotonic() - self._started)
        answer: dict[str, Any] | None = None
        try:
            try:
                response: bytes | None = Path(self._request.response_path).read_bytes()
            except OSError:
                response = None
            answer = answer_of(response)
        except Exception:
            answer = None
        for recorder in self._recorders:
            try:
                if self._question is None or answer is None:
                    recorder.lost_model_call()
                else:
                    recorder.save_model_call(
                        self._question,
                        answer,
                        purpose=self._request.purpose or "unnamed",
                        sent_at=self._sent_at,
                        seconds=seconds,
                    )
            except Exception:
                pass


# -- Selection -----------------------------------------------------------------


ModelClient = CodexCliClient | ClaudeApiClient | OpenCodeGoClient | OpenCodeCliClient


def exec_help_command(executable: str) -> list[str]:
    """Return the command that prints ``codex exec`` help and runs no model."""
    return [executable, "exec", "--help"]


def model_client(backend: str = DEFAULT_BACKEND) -> ModelClient:
    """Return the client for *backend*, the ``backend`` of a model pin."""
    if backend == CODEX_CLI_BACKEND:
        return CodexCliClient()
    if backend == CLAUDE_API_BACKEND:
        return ClaudeApiClient()
    if backend == OPENCODE_GO_BACKEND:
        return OpenCodeGoClient()
    if backend == OPENCODE_CLI_BACKEND:
        return OpenCodeCliClient()
    raise ModelBackendError(f"unknown model backend: {backend!r}")


def model_client_for(pin: Any) -> ModelClient:
    """Return the client for the backend *pin* names; a pin without one uses the default."""
    return model_client(str(getattr(pin, "backend", DEFAULT_BACKEND) or DEFAULT_BACKEND))


def description_model_client() -> ModelClient:
    """Return the client the description pin names, or the default when the pin cannot be read.

    Stage 0 stops the weekly run on an unreadable pin before any stage
    starts, so the default here only keeps construction from raising.
    """
    try:
        return model_client_for(load_description_model_pin())
    except ModelPinError:
        return model_client()


__all__ = [
    "CLAUDE_API_HOST",
    "CLAUDE_DEFAULT_MAX_OUTPUT_TOKENS",
    "CLAUDE_KEY_FILE",
    "CLAUDE_KEY_FILE_DISPLAY",
    "CLAUDE_KEY_NAME",
    "EXA_KEY_FILE",
    "EXA_KEY_FILE_DISPLAY",
    "EXA_KEY_NAME",
    "OPENCODE_CLI_AGENT",
    "OPENCODE_CLI_AUTOSCOUT_COPY",
    "OPENCODE_CLI_AUTOSCOUT_COPY_DISPLAY",
    "OPENCODE_CLI_FALLBACK",
    "OPENCODE_CLI_FOUND_AUTOSCOUT_COPY",
    "OPENCODE_CLI_FOUND_INSTALLER",
    "OPENCODE_CLI_FOUND_ON_PATH",
    "OPENCODE_CLI_MAX_WEB_SEARCHES",
    "OPENCODE_CLI_NAME",
    "OPENCODE_CLI_VERIFIED_VERSIONS",
    "OPENCODE_CLI_WEB_SEARCH_BUDGET",
    "OPENCODE_GO_HOST",
    "OPENCODE_KEY_FILE",
    "OPENCODE_KEY_FILE_DISPLAY",
    "OPENCODE_KEY_NAME",
    "CatalogCheck",
    "CatalogLookup",
    "CatalogVerdict",
    "ClaudeApiClient",
    "CodexCliClient",
    "ModelBackendError",
    "ModelCallRecorder",
    "ModelCallResponder",
    "ModelCallResult",
    "ModelCallStatus",
    "ModelClient",
    "ModelFailure",
    "ModelRequest",
    "ModelUsage",
    "ModelUsageLedger",
    "OpenCodeCliClient",
    "OpenCodeGoClient",
    "PriorExchange",
    "TapedModelCall",
    "answering_model_calls",
    "carries_pm_deal_text",
    "check_against_catalog",
    "claude_output_schema",
    "codex_cli_result",
    "codex_failure",
    "description_model_client",
    "exec_help_command",
    "first_json_object",
    "mentions_publishers_weekly",
    "model_call_answer",
    "model_call_question",
    "model_call_result",
    "model_client",
    "model_client_for",
    "opencode_cli_binary",
    "opencode_cli_config",
    "opencode_cli_environment",
    "opencode_cli_failure",
    "opencode_cli_found",
    "opencode_cli_prompt",
    "opencode_cli_version",
    "opencode_cli_version_number",
    "opencode_refused_before_running",
    "opencode_session",
    "read_claude_key",
    "read_exa_key",
    "read_opencode_catalog",
    "read_opencode_key",
    "recording_model_calls",
    "recording_model_usage",
]

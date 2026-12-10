"""The web tape: a night's HTTP traffic on its Run Tape, recorded and replayed with VCR.py (#1364).

The web tape is part of the Run Tape (:mod:`autoscout.run_tape`): it lives in
the tape directory's ``web/``, one VCR.py cassette per workflow stage, beside
the model calls. VCR.py (the ``tape`` extra, ADR 0027) is imported only here,
lazily: the core installation stays stdlib-only, and without the library a
night that asks for web taping is untaped with
:data:`~autoscout.run_tape.REASON_WEB_LIBRARY_MISSING`.

**The question** of a web request is its method, its URL and its body (VCR.py's
``method``, ``uri`` and ``raw_body`` matchers); request headers are not part
of it and are not stored. A question asked more than once in a stage gets its
answers in the order the night sent it.

**Recording** (:func:`recording_web_requests`) chooses, for the run, the class
each ``http.client`` connection is built from; ``http.client``'s classes keep
their names and identity (only ``HTTPConnection.__new__`` is set while a tape
is open). A connection to a host of a
model provider (:func:`model_provider_hosts`: those calls are on the model
tape, and their keys must never be near a cassette), a connection made in a
stage whose result is saved instead (:func:`never_taped_stages`), or in a
stage the config does not tape, or one made once the tape is finished, is the
ordinary ``http.client`` connection, untouched. Any other is a real connection
whose response copies the bytes the caller reads, as the caller reads them:
the caller gets the real response, reads it with its own size and deadline
bounds, and the recorder reads nothing more. So recording adds no network
time, only the copy and the storing of what was read; a body the caller
stopped reading is recorded as far as it was read, marked incomplete. The
exchange is appended to its stage's cassette when the body ends or the
response is closed. Recording never raises into the run: a request it cannot
record leaves the tape incomplete with
:data:`~autoscout.run_tape.REASON_WEB_REQUEST_NOT_RECORDED`.

**A failed request is an answer too** (#1365). VCR.py records only a response
that came; a request that raised (a refused or dropped connection, a timeout,
a name that does not resolve, a body cut off) would be lost. So the recorder
appends its own entry to the stage's cassette, in the night's order: the
question, when it was sent, how long it took, and the failure as
:mod:`autoscout.recorded_failure` records it, with the ``http.client`` phase
it raised in (``send``: connecting and sending; ``response``: waiting for the
status line; ``read``: reading the body). The caller gets the very exception
the connection raised. A failure that would not come back the same, or one
raised while the request was still being built, is not recorded: the tape is
left incomplete.

**Storage** goes through VCR.py's extension points: :class:`WebTapePersister`
and :data:`SERIALIZER`. A response body is stored once, gzip-compressed, in
``web/bodies/<sha256>.gz``, as soon as its exchange is complete, and the
cassette keeps its digest: a cassette is a small gzip-compressed JSON index,
saved at every stage change and when the tape is finished. Each exchange keeps
the time its request was sent (UTC), the seconds until its headers and until
its body ended, and whether the body was read to its end.

**No secret** (#1366, :mod:`autoscout.tape_secrets`): nothing reaches the disk
that the recorder's scrubber has not cleaned, at the two places a web tape is
written. A cassette is cleaned when it is saved: each request's URL and body,
and each response's headers and status, of the credentials the run holds and
of credential shapes. A body is cleaned in :class:`BodyStore` of the known
credentials only, before its digest is taken. A cookie's value is never kept:
a request's cookies are not part of its question.

**Replay** (:func:`replaying_web_requests`) answers every HTTP request of the
process from the tape, one to the local machine included: a connection that
never connects asks its stage's cassette, loaded in VCR.py's record mode
``none`` on the stage's first question, and hands back VCR.py's played-back
response. A request the stage's cassette has no answer for, and a read
beyond the part of a body the night read, is a Tape Miss naming the stage and
the URL, with any credential-shaped part of the URL redacted; nothing connects.
A replay's question is cleaned as the night's was, before it is looked up.
A request that failed on the night raises the same failure at the same
phase, so ``urllib`` wraps it as it did on the night (a refusal while sending
becomes the same ``URLError``); a body cut off raises after the same bytes.
A replay never waits for a timeout: it raises it at once.

**The door's decisions** (#1422, :mod:`autoscout.door_decisions`): while the
tape records, the Web Door's decision points are counted per stage, kind and
URL, the URL cleaned as a question's is, and each request the door did not let
through for a reason of the moment (a cap used up, a wait refused, a handoff
not kept) is kept in ``web/door-decisions.json.gz``: its stage, kind, URL and
ordinal, where it stopped (before anything was sent, or before which
transport call), when, and its failure as :mod:`autoscout.recorded_failure`
records it, cleaned as a failure on a cassette is. No page content is in it.
The manifest's ``web`` field counts them in ``door_decisions``; a tape
without that field was recorded before #1422. A replay of a tape that has it
gives the door the night's decisions, counted the same way.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import http.client
import json
import os
import re
import threading
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from autoscout import elapsed_time
from autoscout.recorded_failure import dict_keys
from autoscout.run_tape import MANIFEST_FILE
from autoscout.run_tape import REASON_WEB_LIBRARY_MISSING
from autoscout.run_tape import WEB_DIRECTORY
from autoscout.run_tape import WEB_REQUEST
from autoscout.run_tape import RunTapeRecorder
from autoscout.tape_secrets import COOKIE_MARKER
from autoscout.tape_secrets import Scrubber
from autoscout.tape_secrets import encoded_bytes
from autoscout.tape_secrets import leaves
from autoscout.tape_secrets import readable_bytes

# The extra that installs VCR.py, as pyproject.toml names it.
TAPE_EXTRA = "tape"
LIBRARY = "vcrpy"
BODY_DIRECTORY = "bodies"
CASSETTE_SUFFIX = ".json.gz"
# The door's decisions not to send a request (#1422): the file in the web directory, and the manifest's count.
DOOR_DECISIONS_FILE = "door-decisions.json.gz"
DOOR_DECISIONS_FIELD = "door_decisions"
# The manifest's account of the web tape.
MANIFEST_FIELD = "web"
# A fast gzip level: HTML still shrinks several times, at a small cost per megabyte read.
_COMPRESS_LEVEL = 1
_BASE64 = "$base64"
_BODY = "$body"
_COOKIE_HEADERS = frozenset({"set-cookie", "set-cookie2"})


# -- The library ---------------------------------------------------------------------


def _import_vcr() -> Any:
    """VCR.py's modules this module uses; raises ``ImportError`` without the tape extra."""
    import vcr.cassette
    import vcr.errors
    import vcr.matchers
    import vcr.persisters.filesystem
    import vcr.record_mode
    import vcr.request
    import vcr.serialize
    import vcr.stubs

    return vcr


def library_available() -> bool:
    """Whether VCR.py, the tape extra, is installed."""
    try:
        _import_vcr()
    except ImportError:
        return False
    return True


def missing_library_reason() -> str:
    """Why a web tape cannot be written or replayed here, in the words of the workflow log and the replay."""
    return f"{REASON_WEB_LIBRARY_MISSING}: VCR.py is not installed (pip install -e '.[{TAPE_EXTRA}]')"


def model_provider_hosts() -> frozenset[str]:
    """The hosts of the model providers: their calls are on the model tape, never on the web tape."""
    from autoscout.model_client import CLAUDE_API_HOST
    from autoscout.model_client import OPENCODE_GO_HOST
    from autoscout.pw_local_descriptions import DEEPSEEK_HOST

    return frozenset({CLAUDE_API_HOST, OPENCODE_GO_HOST, DEEPSEEK_HOST, "api.openai.com"})


def never_taped_stages() -> dict[str, str]:
    """The stages whose web requests are never on the web tape, with the reason (#1364).

    These passes read a mailbox or Ourhouse's database, and a replay is fed
    their saved results instead of running them (#1367, #1368),
    so it never asks their requests; on a cassette they would only keep a
    subscriber link or Ourhouse's data for no use. Their connections are left untouched,
    as the model providers' are.
    """
    from autoscout import housedb_catalogue_stage
    from autoscout import housedb_precollection
    from autoscout import pm_precollection
    from autoscout import pw_precollection

    replayed = "a replay feeds its saved result (#1367, #1368) and never asks its requests"
    return {
        pm_precollection.WEEKLY_STAGE_NAME: f"reads the Publishers Marketplace mailbox; {replayed}",
        pw_precollection.WEEKLY_STAGE_NAME: f"reads the Publishers Weekly mailbox and its subscriber link; {replayed}",
        housedb_precollection.WEEKLY_STAGE_NAME: f"reads Ourhouse's Housedb database; {replayed}",
        housedb_catalogue_stage.STAGE_NAME: f"reads Ourhouse's Housedb database; {replayed}",
    }


# -- Storage: VCR.py's serializer and persister ---------------------------------------


class _Serializer:
    """VCR.py's serializer extension point: compact JSON, with bytes that are not UTF-8 in base64."""

    @staticmethod
    def serialize(cassette_dict: Mapping[str, Any]) -> str:
        return json.dumps(cassette_dict, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_encoded)

    @staticmethod
    def deserialize(cassette_string: str) -> Any:
        return json.loads(cassette_string, object_hook=_decoded)


SERIALIZER = _Serializer()


def _encoded(value: Any) -> Any:
    if isinstance(value, bytes | bytearray):
        import base64

        return {_BASE64: base64.b64encode(bytes(value)).decode("ascii")}
    raise TypeError(f"a cassette value of type {type(value).__name__} cannot be stored")


def _decoded(value: dict[str, Any]) -> Any:
    if set(value) == {_BASE64}:
        import base64

        return base64.b64decode(value[_BASE64])
    return value


class WebTapePersister:
    """VCR.py's persister extension point: a cassette is one gzip-compressed JSON file, replaced atomically.

    The bodies are not in it: the cassette holds their digests, and
    :class:`BodyStore` holds each body once.
    """

    @classmethod
    def load_cassette(cls, cassette_path: Path | str, serializer: Any) -> Any:
        vcr = _import_vcr()
        path = Path(cassette_path)
        if not path.is_file():
            raise vcr.persisters.filesystem.CassetteNotFoundError()
        try:
            text = gzip.decompress(path.read_bytes()).decode("utf-8")
        except (OSError, EOFError, UnicodeDecodeError) as exc:
            raise vcr.persisters.filesystem.CassetteDecodeError(f"the cassette cannot be read: {exc}") from exc
        return vcr.serialize.deserialize(text, serializer)

    @staticmethod
    def save_cassette(cassette_path: Path | str, cassette_dict: Mapping[str, Any], serializer: Any) -> None:
        vcr = _import_vcr()
        data = gzip.compress(vcr.serialize.serialize(cassette_dict, serializer).encode("utf-8"), mtime=0)
        _replace(Path(cassette_path), data)


def _replace(path: Path, data: bytes) -> None:
    # Only the last directory is made: a tape deleted by its scan is never made again (#1366).
    path.parent.mkdir(exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class BodyStore:
    """The response bodies of a web tape, each stored once, compressed, under its SHA-256 digest. Thread-safe.

    *scrub* cleans a body before it is stored and its digest taken (#1366).
    """

    def __init__(self, directory: Path, scrub: Callable[[bytes], bytes] | None = None) -> None:
        self.directory = directory
        self._scrub = scrub
        self._lock = threading.Lock()
        self._known: set[str] = set()
        self.stored_bytes = 0

    def put(self, data: bytes) -> str:
        """Store *data* unless it is stored already; its digest."""
        return self.store(data)[0]

    def store(self, data: bytes) -> tuple[str, int]:
        """Store *data*, cleaned, unless it is stored already; its digest and the length stored."""
        if self._scrub is not None:
            data = self._scrub(data)
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            if digest in self._known:
                return digest, len(data)
        path = self.directory / f"{digest}.gz"
        if not path.is_file():
            _replace(path, gzip.compress(data, compresslevel=_COMPRESS_LEVEL, mtime=0))
        with self._lock:
            if digest not in self._known:
                self._known.add(digest)
                self.stored_bytes += path.stat().st_size
        return digest, len(data)

    def get(self, digest: str) -> bytes | None:
        """The body stored under *digest*; ``None`` when the tape does not hold it whole."""
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        try:
            data = gzip.decompress((self.directory / f"{digest}.gz").read_bytes())
        except (OSError, EOFError):
            return None
        return data if hashlib.sha256(data).hexdigest() == digest else None

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._known)


def _cassette_names(stages: Mapping[str, str], stage: str) -> str:
    """A cassette file name for *stage*, distinct from those of *stages*."""
    slug = re.sub(r"[^a-z0-9._-]+", "-", stage.lower()).strip("-.") or "stage"
    taken = set(stages.values()) | {DOOR_DECISIONS_FILE}
    name, number = f"{slug}{CASSETTE_SUFFIX}", 1
    while name in taken:
        number += 1
        name = f"{slug}-{number}{CASSETTE_SUFFIX}"
    return name


# -- The URL as a Tape Miss names it ----------------------------------------------------


def shown_url(uri: str) -> str:
    """*uri* without its user information and with any credential-shaped part redacted."""
    from autoscout.secret_redaction import redact_secrets

    try:
        parts = urlsplit(uri)
        host = parts.hostname or ""
        if parts.port is not None:
            host = f"{host}:{parts.port}"
        uri = urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    except ValueError:
        pass
    return redact_secrets(uri)


def _host_of(args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> str:
    """The host name a connection is made to, as ``http.client`` takes it: lower case, without the port."""
    host = str(args[0] if args else kwargs.get("host", "")).strip().lower()
    if host.startswith("["):
        return host[1 : host.find("]")] if "]" in host else host[1:]
    if host.count(":") == 1:
        host = host.split(":", 1)[0]
    return host.rstrip(".")


def _absolute_uri(scheme: str, connection: Any, url: str) -> str:
    """The absolute URI of a request, built exactly as VCR.py's playback connection builds it."""
    if url and not url.startswith("/"):
        return url  # a request through a proxy names the whole URL
    tunnel = getattr(connection, "_tunnel_host", None)
    host = tunnel or connection.host
    port = getattr(connection, "_tunnel_port", None) if tunnel else connection.port
    default = {"https": 443, "http": 80}[scheme]
    postfix = f":{port}" if port != default else ""
    return f"{scheme}://{host}{postfix}{url}"


# -- Installing the dispatchers -----------------------------------------------------------

_INSTALL_LOCK = threading.Lock()
# ``http.client``'s connection classes, as this module found them.
_PLAIN = {"http": http.client.HTTPConnection, "https": http.client.HTTPSConnection}
# The choice of the open tape, if one is open: ``choose(cls, host)``.
_CHOOSE: list[Callable[[type, str], type]] = []


def _scheme_of(cls: type) -> str:
    return "https" if issubclass(cls, _PLAIN["https"]) else "http"


def _new_connection(cls: type, *args: Any, **kwargs: Any) -> Any:
    """``HTTPConnection.__new__`` once a tape has been open: the open tape's choice, else *cls* itself."""
    chosen = cls
    if _CHOOSE:
        try:
            chosen = _CHOOSE[0](cls, _host_of(args, kwargs))
        except Exception:
            chosen = cls
    return object.__new__(chosen if isinstance(chosen, type) and issubclass(chosen, cls) else cls)


@contextlib.contextmanager
def _dispatching(choose: Callable[[type, str], type]) -> Iterator[None]:
    """Build every ``http.client`` connection made until the block ends from the class *choose* picks.

    ``choose(cls, host)`` gets the class the caller asked for (``HTTPConnection``,
    ``HTTPSConnection`` or one derived from them) and the host, and returns that
    class or one derived from it. Only ``HTTPConnection.__new__`` is set: the
    classes keep their names, their identity and their place in ``http.client``,
    so ``isinstance`` checks, classes derived from them and ``http.client``'s own
    ``super(HTTPSConnection, self)`` behave as without a tape. A connection
    whose class *choose* cannot pick is the one the caller asked for.

    The ``__new__`` stays once set, choosing nothing while no tape is open:
    CPython cannot give a class back its built-in ``__new__`` once one was set.
    """
    base = _PLAIN["http"]
    with _INSTALL_LOCK:
        if _CHOOSE:
            raise RuntimeError("a web tape is already open in this process")
        if vars(base).get("__new__") is not _HOOK:
            base.__new__ = _HOOK  # type: ignore[assignment]
        _CHOOSE.append(choose)
    try:
        yield
    finally:
        with _INSTALL_LOCK:
            _CHOOSE.clear()


_HOOK = staticmethod(_new_connection)


class _Derived:
    """Classes deriving a mixin from each connection class asked for, made once each. Thread-safe."""

    def __init__(self, mixin: type, namespace: Mapping[str, Any]) -> None:
        self._mixin = mixin
        self._namespace = namespace
        self._lock = threading.Lock()
        self._made: dict[type, type] = {}

    def __call__(self, cls: type) -> type:
        with self._lock:
            if cls not in self._made:
                namespace = {**self._namespace, "_tape_scheme": _scheme_of(cls), "__module__": __name__}
                self._made[cls] = type(
                    f"{self._mixin.__name__.strip('_')}{cls.__name__}", (self._mixin, cls), namespace
                )
            return self._made[cls]


# -- Recording ---------------------------------------------------------------------------


class _Exchange:
    """One request being recorded and the part of its answer read so far."""

    def __init__(self, recording: _Recording, stage: str, method: str, uri: str) -> None:
        self.recording = recording
        self.stage = stage
        self.method = method
        self.uri = uri
        self.body: bytes | None = None
        self.body_recorded = True
        # On the run's clock, so a test night recorded on a virtual clock keeps its times (#1369).
        self.sent_at = elapsed_time.utc_now()
        self.started = elapsed_time.monotonic()
        self.headers_seconds: float | None = None
        self.status = 0
        self.reason = ""
        self.headers: dict[str, list[str]] = {}
        self.chunks: list[bytes] = []
        self.complete = False
        self.answered = False
        self.done = False
        self.sequence = 0
        # What the request raised on the night, and where (#1365): its record and the phase.
        self.failure: dict[str, Any] | None = None


class _TeeResponse(http.client.HTTPResponse):
    """The real response, copying for the tape the body bytes the caller reads, as it reads them."""

    _tape_exchange: _Exchange | None = None
    _tape_depth = 0
    _tape_closing = False
    _tape_ended = False

    def _tape_read(self, read: Callable[..., Any], *args: Any, into: Any = None) -> Any:
        """Run one read of the caller's; the outermost one copies what it returned, or records what it raised."""
        self._tape_depth += 1
        try:
            result = read(*args)
        except BaseException as exc:
            self._tape_depth -= 1
            exchange = self._tape_exchange
            if exchange is not None and self._tape_depth == 0:
                exchange.recording.failed(exchange, exc, PHASE_READ)
            raise
        self._tape_depth -= 1
        exchange = self._tape_exchange
        if exchange is not None and self._tape_depth == 0:
            data = memoryview(into)[:result] if into is not None else result
            if data:
                exchange.chunks.append(bytes(data))
            if self._tape_ended:
                exchange.recording.finish_exchange(exchange)
        return result

    def read(self, amt: int | None = None) -> bytes:
        return bytes(self._tape_read(super().read, amt))

    def read1(self, n: int = -1) -> bytes:
        return bytes(self._tape_read(super().read1, n))

    def readline(self, limit: int | None = -1) -> bytes:
        return bytes(self._tape_read(super().readline, limit))

    def readinto(self, b: Any) -> int:
        return int(self._tape_read(super().readinto, b, into=b))

    def _close_conn(self) -> None:
        """The body ended (or the response is being closed): the exchange is finished once its last read is copied."""
        super()._close_conn()  # type: ignore[misc]
        exchange = self._tape_exchange
        if exchange is None or self._tape_closing:
            return
        exchange.complete = True
        self._tape_ended = True
        if self._tape_depth == 0:
            exchange.recording.finish_exchange(exchange)

    def close(self) -> None:
        self._tape_closing = True
        try:
            super().close()
        finally:
            exchange = self._tape_exchange
            if exchange is not None:
                exchange.recording.finish_exchange(exchange)


# A request body the tape cannot hold: a file or an iterable, which sending consumes.
_UNREADABLE = b"\x00unreadable"

# Where a request that raised met its failure (#1365): while it was being built (``http.client``'s
# own checks of the method, URL and headers), while connecting and sending, while waiting for the
# status line and headers, or while its body was read.
PHASE_PUTREQUEST = "putrequest"
PHASE_SEND = "send"
PHASE_RESPONSE = "response"
PHASE_READ = "read"
# The phases a replay raises a recorded failure in; a failure while building a request is not one.
_REPLAYED_PHASES = frozenset({PHASE_SEND, PHASE_RESPONSE, PHASE_READ})

# The points of a replayed answer a replay's clock is told of (#1369): the tape gave it, its headers came,
# and it ended (its body was read, given up or failed, or the request failed before a response).
ANSWER_GIVEN = "given"
ANSWER_HEADERS = "headers"
ANSWER_ENDED = "ended"


def _request_body(message_body: Any) -> bytes | None:
    """The body of a request as its question holds it, or :data:`_UNREADABLE`."""
    if message_body is None or isinstance(message_body, bytes | bytearray):
        return None if message_body is None else bytes(message_body)
    if isinstance(message_body, str):
        return message_body.encode("iso-8859-1", "replace")
    return _UNREADABLE


class _RecordingConnection:
    """Mixed into a real connection class: it notes each request's question, and tees its response."""

    response_class = _TeeResponse
    _tape_recording: _Recording
    _tape_scheme = "http"
    _tape_current: _Exchange | None = None

    def connect(self) -> None:
        try:
            super().connect()  # type: ignore[misc]
        except BaseException:
            # A connection opened before any request has no question to keep its failure under (#1365).
            if self._tape_current is None:
                self._tape_recording.lost()
            raise

    def putrequest(self, method: str, url: str, *args: Any, **kwargs: Any) -> None:
        self._tape_current = self._tape_recording.begin(self._tape_scheme, self, method, url)
        try:
            super().putrequest(method, url, *args, **kwargs)  # type: ignore[misc]
        except BaseException as exc:
            self._tape_raised(exc, PHASE_PUTREQUEST)
            raise

    def putheader(self, header: Any, *values: Any) -> None:
        try:
            super().putheader(header, *values)  # type: ignore[misc]
        except BaseException as exc:
            self._tape_raised(exc, PHASE_PUTREQUEST)
            raise

    def endheaders(self, message_body: Any = None, **kwargs: Any) -> None:
        exchange = self._tape_current
        if exchange is not None:
            exchange.body = _request_body(message_body)
            exchange.body_recorded = exchange.body is not _UNREADABLE
        try:
            # Connecting and sending: a refusal, a name that does not resolve or a timeout raises here.
            super().endheaders(message_body, **kwargs)  # type: ignore[misc]
        except BaseException as exc:
            self._tape_raised(exc, PHASE_SEND)
            raise

    def getresponse(self) -> Any:
        exchange, self._tape_current = self._tape_current, None
        try:
            response = super().getresponse()  # type: ignore[misc]
        except BaseException as exc:
            if exchange is not None:
                self._tape_recording.failed(exchange, exc, PHASE_RESPONSE)
            raise
        if exchange is not None and isinstance(response, _TeeResponse):
            self._tape_recording.answered(exchange, response)
        return response

    def _tape_raised(self, exc: BaseException, phase: str) -> None:
        exchange, self._tape_current = self._tape_current, None
        if exchange is not None:
            self._tape_recording.failed(exchange, exc, phase)


class _Recording:
    """The web tape of one start being written: the stages' cassettes and the bodies. Never raises into the run."""

    def __init__(self, recorder: RunTapeRecorder, vcr: Any) -> None:
        self._recorder = recorder
        self._vcr = vcr
        self._lock = threading.Lock()
        self._providers = model_provider_hosts()
        self._untaped_stages = frozenset(never_taped_stages())
        self._derived = _Derived(_RecordingConnection, {"_tape_recording": self})
        self._directory: Path | None = None
        self._store: BodyStore | None = None
        self._cassettes: dict[str, Any] = {}
        self._files: dict[str, str] = {}
        self._dirty: set[str] = set()
        self._pending: dict[int, _Exchange] = {}
        # Each exchange as the cassette stores it, cleaned once (#1366), by the identity of its response.
        self._stored: dict[int, tuple[Any, tuple[Any, dict[str, Any]]]] = {}
        self._sequence = 0
        self._requests = 0
        self._broken = False
        self._finished = False
        # The door's decision points counted per stage, kind and cleaned URL, and its refusals (#1422).
        self._door_counts: dict[tuple[str, str, str], int] = {}
        self._door_refusals: list[dict[str, Any]] = []
        self._door_dirty = False

    # The dispatcher's choice.

    def choose(self, cls: type, host: str) -> type:
        if self._finished or self._broken or host in self._providers:
            return cls
        if not self._taped(self._recorder.stage):
            return cls
        return self._derived(cls)

    def _taped(self, stage: str) -> bool:
        return stage not in self._untaped_stages and self._recorder.selection.tapes(WEB_REQUEST, stage)

    # The exchanges.

    def begin(self, scheme: str, connection: Any, method: str, url: str) -> _Exchange | None:
        """The exchange of a request *connection* starts sending; ``None`` when it is not recorded."""
        try:
            stage = self._recorder.stage
            if self._finished or self._broken or not self._taped(stage):
                return None
            exchange = _Exchange(self, stage, str(method), _absolute_uri(scheme, connection, url))
            with self._lock:
                self._sequence += 1
                exchange.sequence = self._sequence
            return exchange
        except Exception:
            self._lost()
            return None

    def answered(self, exchange: _Exchange, response: _TeeResponse) -> None:
        try:
            exchange.headers_seconds = elapsed_time.monotonic() - exchange.started
            exchange.status = int(response.status)
            exchange.reason = str(response.reason)
            headers: dict[str, list[str]] = {}
            for name, value in response.headers.items():
                headers.setdefault(name, []).append(_kept_header(name, value))
            exchange.headers = headers
            exchange.answered = True
            # A body known to be empty is whole however little the caller reads of it.
            exchange.complete = response.length == 0 or str(getattr(response, "_method", "")).upper() == "HEAD"
            with self._lock:
                self._pending[id(exchange)] = exchange
            response._tape_exchange = exchange
            if response.isclosed():
                self.finish_exchange(exchange)
        except Exception:
            self._lost()

    def failed(self, exchange: _Exchange, exc: BaseException, phase: str) -> None:
        """The request of *exchange* raised *exc* in *phase*: it is put on the tape as that failure (#1365).

        The caller gets *exc* itself, unchanged. A failure that would not come
        back as the same one, or one met while the request was being built,
        is not recorded and leaves the tape incomplete.
        """
        try:
            from autoscout.recorded_failure import failure_record

            if phase not in _REPLAYED_PHASES:
                raise ValueError(f"a failure in {phase} is not replayed")
            exchange.failure = {**failure_record(exc), "phase": phase}
            exchange.complete = False
        except Exception:
            with self._lock:
                exchange.done = True
                self._pending.pop(id(exchange), None)
            self._lost()
            return
        self.finish_exchange(exchange)

    def lost(self) -> None:
        """A request ran that cannot be put on the tape: the tape is incomplete."""
        self._lost()

    def finish_exchange(self, exchange: _Exchange) -> None:
        """Put a finished exchange on its stage's cassette; the body read so far is its body."""
        with self._lock:
            if exchange.done:
                return
            exchange.done = True
            self._pending.pop(id(exchange), None)
        seconds = elapsed_time.monotonic() - exchange.started
        try:
            if not exchange.body_recorded:
                self._lost()
                return
            directory = self._web_directory()
            store = self._store
            if directory is None or store is None:
                return
            request = self._vcr.request.Request(exchange.method, exchange.uri, exchange.body, {})
            response = self._taped_answer(exchange, store, seconds)
            with self._lock:
                cassette = self._cassette(exchange.stage)
                cassette.append(request, response)
                self._dirty.add(exchange.stage)
                self._requests += 1
            self._recorder.count_web_request(exchange.stage)
        except Exception:
            self._lost()

    def _taped_answer(self, exchange: _Exchange, store: BodyStore, seconds: float) -> dict[str, Any]:
        """What the cassette keeps of the answer: the response, as far as it was read, or the failure, or both.

        Every exchange keeps the time its request was sent and the seconds
        until it ended; one that got a response keeps the seconds until its
        headers too. A request that raised before its response keeps no status,
        headers or body.
        """
        recorded: dict[str, Any] = {
            "sequence": exchange.sequence,
            "sent_at": exchange.sent_at.isoformat(),
            "seconds": round(seconds, 6),
        }
        answer: dict[str, Any] = {"recorded": recorded}
        if exchange.failure is not None:
            answer["failure"] = exchange.failure
        if not exchange.answered:
            return answer
        body = b"".join(exchange.chunks)
        exchange.chunks = []
        digest, size = store.store(body)
        recorded["headers_seconds"] = round(exchange.headers_seconds or 0.0, 6)
        return {
            **answer,
            "status": {"code": exchange.status, "message": exchange.reason},
            # A body whose stored length changed keeps its true length (#1366).
            "headers": (
                _with_length(exchange.headers, size) if size != len(body) and exchange.complete else exchange.headers
            ),
            "body": {_BODY: digest, "size": size, "complete": exchange.complete},
        }

    # The door's decisions (#1422).

    def door_opened(self, kind: str, url: str) -> tuple[str, str, str, int] | None:
        """Count one decision point of the door; its note, or ``None`` when its stage is not taped."""
        try:
            stage = self._recorder.stage
            if self._finished or self._broken or not self._taped(stage):
                return None
            if self._web_directory() is None:
                return None
            cleaned, _body = self._recorder.scrubber.web_question(str(url), None)
            key = (stage, str(kind), cleaned)
            with self._lock:
                ordinal = self._door_counts.get(key, 0) + 1
                self._door_counts[key] = ordinal
            return (*key, ordinal)
        except Exception:
            self._lost()
            return None

    def door_refused(self, note: tuple[str, str, str, int], exc: Exception, phase: str, sent: int) -> None:
        """Keep the refusal of the request *note* counted: *exc*, raised in *phase* after *sent* calls."""
        try:
            from autoscout.recorded_failure import failure_record

            stage, kind, url, ordinal = note
            refusal = {
                "stage": stage,
                "kind": kind,
                "url": url,
                "ordinal": ordinal,
                "phase": phase,
                "sent": int(sent),
                # On the run's clock, so a replay's clock moves to when the night decided (#1369).
                "decided_at": elapsed_time.utc_now().isoformat(),
                "failure": self._recorder.scrubber.answer(failure_record(exc)),
            }
            with self._lock:
                if self._finished:
                    return
            # Counted first, then kept, as a web request is: a scan that saves the refusal reads the whole
            # tape again (#1366). A tape finished in between keeps it not; the count then only makes the
            # next scan read the whole tape, never a refusal unread.
            self._recorder.count_door_refusal()
            with self._lock:
                if self._finished:
                    return
                self._door_refusals.append(refusal)
                self._door_dirty = True
        except Exception:
            self._lost()

    def _save_door_refusals(self) -> None:
        with self._lock:
            if not self._door_dirty or self._directory is None:
                return
            self._door_dirty = False
            refusals = list(self._door_refusals)
            path = self._directory / DOOR_DECISIONS_FILE
        try:
            data = json.dumps({"refusals": refusals}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            _replace(path, gzip.compress(data.encode("utf-8"), mtime=0))
        except Exception:
            with self._lock:
                self._door_dirty = True
            self._lost()

    # The cassettes.

    def _web_directory(self) -> Path | None:
        with self._lock:
            if self._directory is not None or self._broken:
                return self._directory
        directory = self._recorder.web_directory()
        if directory is not None:
            try:
                (directory / BODY_DIRECTORY).mkdir(parents=True, exist_ok=True)
            except OSError:
                directory = None
        with self._lock:
            if directory is None:
                self._broken = True
            elif self._directory is None:
                self._directory = directory
                self._store = BodyStore(directory / BODY_DIRECTORY, scrub=self._recorder.scrubber.data)
            return self._directory

    def _cassette(self, stage: str) -> Any:
        """The cassette of *stage*; called under the lock."""
        cassette = self._cassettes.get(stage)
        if cassette is None:
            assert self._directory is not None
            self._files[stage] = _cassette_names(self._files, stage)
            cassette = self._vcr.cassette.Cassette(
                path=self._directory / self._files[stage],
                serializer=SERIALIZER,
                persister=WebTapePersister,
                record_mode=self._vcr.record_mode.RecordMode.ALL,
                match_on=_match_on(self._vcr),
            )
            self._cassettes[stage] = cassette
        return cassette

    def checkpoint(self) -> dict[str, Any]:
        """Save the cassettes changed since the last save; the manifest's account of the web tape."""
        with self._lock:
            saved = [(stage, self._cassettes[stage], list(self._cassettes[stage].data)) for stage in self._dirty]
            self._dirty = set()
        for stage, cassette, interactions in saved:
            try:
                ordered = [
                    self._cleaned(request, answer)
                    for request, answer in sorted(interactions, key=lambda pair: pair[1]["recorded"]["sequence"])
                ]
                WebTapePersister.save_cassette(
                    cassette.path,
                    {"requests": [request for request, _ in ordered], "responses": [answer for _, answer in ordered]},
                    SERIALIZER,
                )
            except Exception:
                with self._lock:
                    self._dirty.add(stage)
                self._lost()
        self._save_door_refusals()
        return self._account()

    def _cleaned(self, request: Any, response: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        """The exchange as the cassette stores it: cleaned of credentials (#1366), once per exchange.

        Every exchange a cassette holds is saved through here, so whatever an
        exchange records (its question, its answer's headers and status, or
        anything added to it later) is cleaned before it reaches the disk.
        """
        with self._lock:
            kept = self._stored.get(id(response))
        if kept is not None and kept[0] is response:
            return kept[1]
        scrubber = self._recorder.scrubber
        uri, body = scrubber.web_question(str(request.uri), request.body)
        cleaned = scrubber.question(
            {name: value for name, value in response.items() if name not in ("headers", "body", "failure")}
        )
        if "failure" in response:
            # Its strings were cleaned of shapes when it was recorded (#1365); its bytes may be a body's.
            cleaned["failure"] = scrubber.answer(response["failure"])
        if "headers" in response:
            cleaned["headers"] = {
                name: [scrubber.header(name, value) for value in values] for name, values in response["headers"].items()
            }
        if "body" in response:
            cleaned["body"] = response["body"]
        stored = (self._vcr.request.Request(request.method, uri, body, {}), cleaned)
        with self._lock:
            self._stored[id(response)] = (response, stored)
        return stored

    def abandon(self) -> None:
        """Stop recording at once and write nothing more: the tape is being deleted (#1366)."""
        with self._lock:
            self._finished = True
            self._broken = True
            self._dirty = set()
            self._door_dirty = False
            self._pending = {}
            self._directory = None
            self._store = None

    def finish(self) -> dict[str, Any]:
        """Record what was read of each answer still open, save every cassette and stop recording."""
        with self._lock:
            self._finished = True
            pending = list(self._pending.values())
        for exchange in pending:
            self.finish_exchange(exchange)
        return self.checkpoint()

    def _account(self) -> dict[str, Any]:
        with self._lock:
            if self._directory is None:
                return {}
            store = self._store
            return {
                MANIFEST_FIELD: {
                    "library": f"{LIBRARY}=={_library_version()}",
                    "cassettes": {
                        stage: f"{self._directory.name}/{name}" for stage, name in sorted(self._files.items())
                    },
                    "requests": self._requests,
                    DOOR_DECISIONS_FIELD: len(self._door_refusals),
                    "bodies": store.count if store is not None else 0,
                    "body_bytes_stored": store.stored_bytes if store is not None else 0,
                }
            }

    def _lost(self) -> None:
        self._recorder.lost_web_request()


def _kept_header(name: str, value: str) -> str:
    """A response header as the tape keeps it: a cookie without its value (#1366).

    A request's cookies are not part of its question, so a replay needs no
    cookie value; a fixed one, never derived from the value, gives nothing away.
    """
    if name.lower() not in _COOKIE_HEADERS:
        return value
    cookie, separator, attributes = value.partition(";")
    cookie_name, equals, _cookie_value = cookie.partition("=")
    if not equals:
        return value
    return f"{cookie_name}={COOKIE_MARKER}{separator}{attributes}"


def _with_length(headers: Mapping[str, list[str]], size: int) -> dict[str, list[str]]:
    """*headers* with the length of a body the cleaning shortened or lengthened."""
    return {name: [str(size)] if name.lower() == "content-length" else list(values) for name, values in headers.items()}


def _library_version() -> str:
    try:
        from importlib.metadata import version

        return version(LIBRARY)
    except Exception:
        return ""


def _match_on(vcr: Any) -> tuple[Callable[..., Any], ...]:
    """The question of a web request: its method, its URL and its body."""
    return (vcr.matchers.method, vcr.matchers.uri, vcr.matchers.raw_body)


@contextlib.contextmanager
def recording_web_requests(recorder: RunTapeRecorder | None) -> Iterator[None]:
    """Record the run's HTTP traffic on *recorder*'s tape while the block runs, as its config asks.

    Without VCR.py the night is untaped, with
    :data:`~autoscout.run_tape.REASON_WEB_LIBRARY_MISSING`. Never raises
    into the run: anything that goes wrong leaves the tape incomplete.
    """
    if recorder is None or not recorder.selection.wants(WEB_REQUEST):
        yield
        return
    try:
        vcr = _import_vcr()
    except ImportError:
        recorder.refuse(REASON_WEB_LIBRARY_MISSING)
        yield
        return
    try:
        recording = _Recording(recorder, vcr)
        dispatching = _dispatching(recording.choose)
        dispatching.__enter__()
    except Exception:
        recorder.lost_web_request()
        yield
        return
    recorder.attach_web(recording)
    from autoscout import door_decisions

    # The door's decisions not to send a request go on the same tape (#1422).
    door: contextlib.AbstractContextManager[None] | None = door_decisions.recording(recording)
    try:
        door.__enter__()  # type: ignore[union-attr]
    except Exception:
        door = None
        recorder.lost_web_request()
    try:
        yield
    finally:
        if door is not None:
            door.__exit__(None, None, None)
        dispatching.__exit__(None, None, None)
        recording.finish()


# -- Reading -----------------------------------------------------------------------------


@dataclass(frozen=True)
class TapedWebRequest:
    """One web request of a tape and what the night read of its answer."""

    stage: str
    method: str
    uri: str
    body: bytes | None
    status: int
    headers: dict[str, list[str]]
    answer: bytes | None
    complete: bool
    sent_at: datetime
    seconds: float
    headers_seconds: float
    # What the request raised on the night, with the phase it raised in (#1365); ``None`` for an answer.
    failure: dict[str, Any] | None = None


def _cassettes(manifest: Any) -> dict[str, str]:
    web = manifest.get(MANIFEST_FIELD) if isinstance(manifest, dict) else None
    cassettes = web.get("cassettes") if isinstance(web, dict) else None
    if not isinstance(cassettes, dict):
        return {}
    pattern = rf"{WEB_DIRECTORY}/[a-z0-9._-]+{re.escape(CASSETTE_SUFFIX)}"
    # Only a cassette of the tape's own web directory is ever read.
    return {str(stage): str(path) for stage, path in cassettes.items() if re.fullmatch(pattern, str(path))}


def web_tape_held(directory: Path) -> bool:
    """Whether the tape in *directory* holds web requests, by its manifest."""
    try:
        manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool(_cassettes(manifest))


def read_web_tape(directory: Path) -> list[TapedWebRequest]:
    """Every web request on the tape in *directory*, stage by stage in the order each was sent.

    Raises ``ImportError`` without VCR.py, and ``OSError`` or ``ValueError``
    for a tape that cannot be read.
    """
    _import_vcr()
    manifest = json.loads((directory / MANIFEST_FILE).read_text(encoding="utf-8"))
    store = BodyStore(directory / WEB_DIRECTORY / BODY_DIRECTORY)
    taped: list[TapedWebRequest] = []
    for stage, relative in sorted(_cassettes(manifest).items()):
        requests, responses, *_ = WebTapePersister.load_cassette(directory / relative, SERIALIZER)
        for request, response in zip(requests, responses, strict=True):
            body = response.get("body")
            recorded = response.get("recorded") or {}
            failure = response.get("failure")
            taped.append(
                TapedWebRequest(
                    stage=stage,
                    method=str(request.method),
                    uri=str(request.uri),
                    body=request.body,
                    status=int((response.get("status") or {}).get("code", 0)),
                    headers={name: list(values) for name, values in (response.get("headers") or {}).items()},
                    answer=store.get(str(body.get(_BODY, ""))) if isinstance(body, dict) else None,
                    complete=bool(body.get("complete")) if isinstance(body, dict) else False,
                    sent_at=datetime.fromisoformat(str(recorded["sent_at"])),
                    seconds=float(recorded["seconds"]),
                    headers_seconds=float(recorded.get("headers_seconds", 0.0)),
                    failure=dict(failure) if isinstance(failure, dict) else None,
                )
            )
    return taped


def scanned_parts(directory: Path) -> list[tuple[str, str | bytes, bool]]:
    """The parts of the web tape of the tape in *directory* the scan reads one by one (#1366).

    Every cassette in the web directory is read, listed in the manifest or
    not: each request's method and URL, its body, each response header as
    ``Name: value`` and each string of the rest of the response but its body,
    read for credential shapes too; and the bytes a failure keeps in base64
    (#1365), such as the part of a body read before it was cut off, read for
    the known values only, as a body is. The door's decisions (#1422) are read
    the same way: each refusal's URL and every string of its failure for
    shapes too, the failure's bytes for the known values.
    """
    web = directory / WEB_DIRECTORY
    if not web.is_dir():
        return []
    parts: list[tuple[str, str | bytes, bool]] = []
    for path in sorted(web.glob(f"*{CASSETTE_SUFFIX}")):
        relative = path.relative_to(directory).as_posix()
        if path.name == DOOR_DECISIONS_FILE:
            stored = json.loads(readable_bytes(path).decode("utf-8"))
            for refusal in (stored.get("refusals") if isinstance(stored, dict) else None) or []:
                parts += [(relative, text, True) for text in leaves(refusal)]
                parts += [(relative, key, True) for key in dict_keys(refusal)]
                parts += [(relative, data, False) for data in encoded_bytes(refusal)]
            continue
        cassette = SERIALIZER.deserialize(readable_bytes(path).decode("utf-8"))
        for interaction in cassette.get("interactions") or []:
            request, response = interaction.get("request") or {}, interaction.get("response") or {}
            parts.append((relative, f"{request.get('method', '')} {request.get('uri', '')}", True))
            body = request.get("body")
            if isinstance(body, bytes | str) and body:
                parts.append((relative, body, True))
            for name, values in (response.get("headers") or {}).items():
                parts += [(relative, f"{name}: {value}", True) for value in values]
            rest = {name: value for name, value in response.items() if name not in ("headers", "body")}
            parts += [(relative, text, True) for text in leaves(rest)]
            parts += [(relative, key, True) for key in dict_keys(rest)]
            parts += [(relative, data, False) for data in encoded_bytes(rest)]
    return parts


# -- Replay -----------------------------------------------------------------------------


class _Replaying:
    """The answers of a web tape, given out per stage; VCR.py's playback connections ask it. Thread-safe."""

    def __init__(
        self,
        directory: Path,
        manifest: Mapping[str, Any],
        vcr: Any,
        *,
        stage: Callable[[], str],
        miss: Callable[[str, str], BaseException],
        ended: Callable[[], bool],
        timed: Callable[[Mapping[str, Any], str], None] | None = None,
    ) -> None:
        self._files = _cassettes(manifest)
        self._timed = timed
        self._directory = directory
        self._store = BodyStore(directory / WEB_DIRECTORY / BODY_DIRECTORY)
        # The placeholders this replay gives for the night's credentials (#1366).
        self._scrubber = Scrubber.for_replay(manifest)
        self._vcr = vcr
        self._stage = stage
        self._miss = miss
        self._ended = ended
        self._lock = threading.Lock()
        self._loaded: dict[str, Any] = {}
        # The night's door decisions (#1422): ``None`` for a tape recorded before them.
        self._door_refusals = _door_refusals(directory, manifest)
        self._door_counts: dict[tuple[str, str, str], int] = {}

    @property
    def keeps_door_decisions(self) -> bool:
        """Whether the night kept the Web Door's decisions not to send a request (#1422)."""
        return self._door_refusals is not None

    def door_refusal(self, kind: str, url: str) -> Any:
        """The night's refusal at this decision point of the door, counted as the night counted it; ``None`` if it went on."""
        from autoscout.door_decisions import NightRefusal

        stage = self._stage()
        cleaned, _body = self._scrubber.web_question(str(url), None)
        key = (stage, str(kind), cleaned)
        with self._lock:
            ordinal = self._door_counts.get(key, 0) + 1
            self._door_counts[key] = ordinal
            refusal = (self._door_refusals or {}).pop((*key, ordinal), None)
        if refusal is None:
            return None

        def raised() -> Exception:
            from autoscout.recorded_failure import raised_again

            # The night decided then: the asking thread's clock moves there, never back (#1369).
            self.reached({"recorded": {"sent_at": refusal["decided_at"], "seconds": 0.0}}, ANSWER_ENDED)
            return raised_again(refusal["failure"])

        return NightRefusal(str(refusal["phase"]), int(refusal["sent"]), raised)

    def _cassette(self, stage: str) -> Any:
        """The cassette of *stage*, loaded on its first question; ``None`` when the night recorded none. Locked."""
        if stage not in self._loaded:
            relative = self._files.get(stage)
            cassette = None
            if relative is not None:
                cassette = self._vcr.cassette.Cassette.load(
                    path=self._directory / relative,
                    serializer=SERIALIZER,
                    persister=WebTapePersister,
                    record_mode=self._vcr.record_mode.RecordMode.NONE,
                    match_on=_match_on(self._vcr),
                )
            self._loaded[stage] = cassette
        return self._loaded[stage]

    def question(self, method: str, uri: str, body: bytes | None) -> Any:
        """The question of a request, cleaned as the night's was stored (#1366): what is looked up and named."""
        uri, body = self._scrubber.web_question(uri, body)
        return self._vcr.request.Request(method, uri, body, {})

    def play(self, request: Any) -> dict[str, Any]:
        """The recorded answer to the cleaned *request* in the asking stage, its body restored; a Tape Miss when there is none."""
        stage = self._stage()
        question = f"a web request {request.method} {shown_url(request.uri)}"
        body = getattr(request, "body", None)
        if body == _UNREADABLE:
            question += " with a body the tape cannot hold"
        elif body:
            question += f" with a body of {len(body)} bytes"
        if self._ended():
            raise self._miss(question, stage)
        with self._lock:
            cassette = self._cassette(stage)
            recorded = (
                cassette.play_response(request)
                if cassette is not None and cassette.can_play_response_for(request)
                else None
            )
        if recorded is None:
            raise self._miss(question, stage)
        self.reached(recorded, ANSWER_GIVEN)
        if "status" not in recorded:
            # The request raised before its response (#1365): there is only the failure to give.
            return dict(recorded)
        reference = recorded.get("body") or {}
        data = self._store.get(str(reference.get(_BODY, "")))
        if data is None:
            raise self._miss(f"{question}: its answer's body is missing from the tape", stage)
        return {
            **recorded,
            "headers": {name: list(values) for name, values in (recorded.get("headers") or {}).items()},
            "body": {"string": data, "complete": bool(reference.get("complete"))},
        }

    def reached(self, recorded: Mapping[str, Any], point: str) -> None:
        """Tell the replay's clock that the answer *recorded* reached *point*: given, its headers, its end (#1369)."""
        if self._timed is not None:
            times = recorded.get("recorded")
            self._timed(times if isinstance(times, Mapping) else {}, point)

    def miss_unasked(self) -> BaseException:
        return self._miss("an answer asked for before any request was sent", self._stage())

    def miss_beyond(self, request: Any, read: int) -> BaseException:
        question = f"the answer to {request.method} {shown_url(request.uri)} beyond the {read} bytes the night read"
        return self._miss(question, self._stage())

    def raised_in(self, recorded: Mapping[str, Any], phase: str) -> BaseException | None:
        """The failure the night met in *phase* of the request *recorded* answers, raised again; ``None`` if none."""
        failure = recorded.get("failure")
        if not isinstance(failure, Mapping) or failure.get("phase") != phase:
            return None
        from autoscout.recorded_failure import raised_again

        return raised_again(failure)


def _door_refusals(
    directory: Path, manifest: Mapping[str, Any]
) -> dict[tuple[str, str, str, int], dict[str, Any]] | None:
    """The night's door refusals by stage, kind, URL and ordinal (#1422); ``None`` for a tape that kept no decisions.

    Raises ``ValueError`` or ``OSError`` for a file the manifest counts that
    cannot be read or holds something else.
    """
    from autoscout.door_decisions import KINDS
    from autoscout.door_decisions import PHASES

    web = manifest.get(MANIFEST_FIELD) if isinstance(manifest, Mapping) else None
    count = web.get(DOOR_DECISIONS_FIELD) if isinstance(web, Mapping) else None
    if count is None:
        return None
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise ValueError(f"the web tape counts its door decisions as {count!r}")
    if not count:
        return {}
    stored = json.loads(gzip.decompress((directory / WEB_DIRECTORY / DOOR_DECISIONS_FILE).read_bytes()))
    listed = stored.get("refusals") if isinstance(stored, dict) else None
    if not isinstance(listed, list):
        raise ValueError("the web tape's door decisions are not a list of refusals")
    refusals: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    for refusal in listed:
        if not (
            isinstance(refusal, dict)
            and all(isinstance(refusal.get(name), str) for name in ("stage", "kind", "url", "phase", "decided_at"))
            and refusal["kind"] in KINDS
            and refusal["phase"] in PHASES
            and all(type(refusal.get(name)) is int and refusal[name] >= 0 for name in ("ordinal", "sent"))
            and isinstance(refusal.get("failure"), dict)
            and _a_time(refusal["decided_at"])
        ):
            raise ValueError("the web tape's door decisions hold a refusal this code cannot read")
        refusals[(refusal["stage"], refusal["kind"], refusal["url"], refusal["ordinal"])] = refusal
    if len(refusals) != count:
        raise ValueError(f"the web tape counts {count} door decisions and holds {len(refusals)}")
    return refusals


def _a_time(value: str) -> bool:
    """Whether *value* is a time of day with its zone, as the replay's clock reads a recorded time."""
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def _replay_classes(replaying: _Replaying, vcr: Any) -> _Derived:
    """The replayed connection class for each connection class asked for, answering from *replaying*."""

    class ReplayedResponse(vcr.stubs.VCRHTTPResponse):  # type: ignore[name-defined,misc]
        """VCR.py's played-back response; reading past the part of a body the night read is a Tape Miss."""

        def __init__(self, recorded: dict[str, Any], request: Any) -> None:
            super().__init__(recorded, request.uri)
            self._tape_request = request
            self._tape_recorded = recorded
            self._tape_complete = bool(recorded["body"].get("complete"))
            self._tape_failure = replaying.raised_in(recorded, PHASE_READ)
            self._tape_timed = False

        def _tape_end(self) -> None:
            # The body ended, was given up or failed: the night's time is the end of the request (#1369).
            if not self._tape_timed:
                self._tape_timed = True
                replaying.reached(self._tape_recorded, ANSWER_ENDED)

        def _tape_read(self, data: Any) -> Any:
            if self._content.tell() >= len(self._content.getbuffer()):
                self._tape_end()
            return data

        def _tape_beyond(self) -> BaseException:
            # The read the night's body read failed at raises that failure, once (#1365); any other is a Tape Miss.
            left = len(self._content.getbuffer()) - self._content.tell()
            failure = self._tape_failure
            if failure is not None and left == 0:
                self._tape_failure = None
                self._tape_end()
                return failure
            return replaying.miss_beyond(self._tape_request, len(self._content.getbuffer()))

        def _tape_checked(self, data: Any, asked: Any) -> Any:
            # A read the night never made: one that found nothing left of a body the night did not read to its end.
            if not data and asked != 0 and not self._tape_complete:
                raise self._tape_beyond()
            return self._tape_read(data)

        def read(self, amt: Any = None, *args: Any, **kwargs: Any) -> Any:
            # On the night a whole read, or one of more bytes than are left, would have read to the body's end.
            left = len(self._content.getbuffer()) - self._content.tell()
            if not self._tape_complete and (amt is None or amt < 0 or amt > left):
                raise self._tape_beyond()
            return self._tape_read(super().read(amt, *args, **kwargs))

        def read1(self, *args: Any, **kwargs: Any) -> Any:
            return self._tape_checked(super().read1(*args, **kwargs), args[0] if args else -1)

        def readline(self, *args: Any, **kwargs: Any) -> Any:
            return self._tape_checked(super().readline(*args, **kwargs), args[0] if args else -1)

        def readinto(self, *args: Any, **kwargs: Any) -> Any:
            return self._tape_checked(super().readinto(*args, **kwargs), len(args[0]) if args else 0)

        def close(self) -> None:
            # VCR.py's close() returns True, and ``io``'s ``__exit__`` returns what close() returns: an
            # exception raised inside ``with urlopen(...) as response:`` would be swallowed in a replay.
            self._tape_end()
            super().close()

    class ReplayedConnection:
        """Mixed into the connection class asked for: it never connects, and answers from the tape."""

        _tape_scheme = "http"
        _tape_question: tuple[str, str] | None = None
        _tape_answer: tuple[Any, dict[str, Any]] | None = None

        def connect(self) -> None:
            return None

        def putrequest(self, method: str, url: str, *args: Any, **kwargs: Any) -> None:
            self._tape_question = (str(method), _absolute_uri(self._tape_scheme, self, url))
            self._tape_answer = None

        def putheader(self, header: Any, *values: Any) -> None:
            return None

        def endheaders(self, message_body: Any = None, **kwargs: Any) -> None:
            # The question is whole once its body is known: it is answered here, where the night connected and sent.
            question, self._tape_question = self._tape_question, None
            if question is None:
                raise replaying.miss_unasked()
            request = replaying.question(question[0], question[1], _request_body(message_body))
            recorded = replaying.play(request)
            failure = replaying.raised_in(recorded, PHASE_SEND)
            if failure is not None:
                replaying.reached(recorded, ANSWER_ENDED)
                raise failure
            self._tape_answer = (request, recorded)

        def send(self, data: Any) -> None:
            return None

        def getresponse(self) -> Any:
            answer, self._tape_answer = self._tape_answer, None
            if answer is None:
                raise replaying.miss_unasked()
            request, recorded = answer
            failure = replaying.raised_in(recorded, PHASE_RESPONSE)
            if failure is not None:
                replaying.reached(recorded, ANSWER_ENDED)
                raise failure
            replaying.reached(recorded, ANSWER_HEADERS)
            return ReplayedResponse(recorded, request)

    return _Derived(ReplayedConnection, {})


@contextlib.contextmanager
def replaying_web_requests(
    directory: Path,
    manifest: Mapping[str, Any],
    *,
    stage: Callable[[], str],
    miss: Callable[[str, str], BaseException],
    ended: Callable[[], bool] = lambda: False,
    timed: Callable[[Mapping[str, Any], str], None] | None = None,
) -> Iterator[None]:
    """Answer every HTTP request of the process from the web tape in *directory* while the block runs.

    ``stage()`` is the stage the asking thread is in; ``miss(question, stage)``
    is the exception a question without an answer raises.
    ``timed(times, point)``, on the asking thread, is told the recorded times
    of each answer (``sent_at``, ``headers_seconds``, ``seconds``) when it is
    given (:data:`ANSWER_GIVEN`), when its headers come
    (:data:`ANSWER_HEADERS`) and when it ends (:data:`ANSWER_ENDED`), so a
    replay's virtual clock can follow the night (#1369). Raises
    ``ImportError`` without VCR.py.
    """
    from autoscout import door_decisions

    vcr = _import_vcr()
    replaying = _Replaying(directory, manifest, vcr, stage=stage, miss=miss, ended=ended, timed=timed)
    derived = _replay_classes(replaying, vcr)
    with _dispatching(lambda cls, host: derived(cls)):
        if not replaying.keeps_door_decisions:
            # Recorded before #1422: the door decides as it did when the tape was recorded.
            yield
            return
        with door_decisions.replaying(replaying):
            yield


__all__ = [
    "ANSWER_ENDED",
    "ANSWER_GIVEN",
    "ANSWER_HEADERS",
    "BODY_DIRECTORY",
    "LIBRARY",
    "MANIFEST_FIELD",
    "SERIALIZER",
    "TAPE_EXTRA",
    "BodyStore",
    "TapedWebRequest",
    "WebTapePersister",
    "library_available",
    "missing_library_reason",
    "model_provider_hosts",
    "never_taped_stages",
    "read_web_tape",
    "recording_web_requests",
    "replaying_web_requests",
    "scanned_parts",
    "shown_url",
    "web_tape_held",
]

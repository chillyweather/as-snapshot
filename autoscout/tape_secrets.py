"""No secret on a Run Tape (#1366): what is removed before anything is stored, and the scan after the run.

A Run Tape (:mod:`autoscout.run_tape`, :mod:`autoscout.web_tape`) may be copied
to another machine, so no credential may be on it. Two layers remove them when
the tape is written, in the one place each kind of record is stored:

- **Known values.** The run knows the values of the credentials it holds
  (:data:`CREDENTIALS`, read from the environment and the operator's key
  files, every environment variable whose name says it holds a credential,
  and a value the run learns while it runs, such as the Publishers Weekly
  subscriber link, :func:`hold`). Every occurrence of such a value, as it is
  or encoded for a URL, a JSON string or HTML, is replaced anywhere on the
  tape by a fixed marker that names it, ``[removed:<NAME>]``. No value is
  ever written to disk or logged to do this.
- **Shapes.** :func:`autoscout.secret_redaction.redact_secrets` replaces what
  looks like a credential (``token=``, ``api_key=``, a ``Bearer`` value, a
  prefixed key) in what AutoScout sent (each request's URL and body, each
  model call's question, the manifest) and in the response headers. Response
  bodies, model answers and saved results are public pages and the passes'
  data, where such shapes are often not ours (an analytics id, a public map
  key): they are cleaned of known values only.

A marker never depends on the value it replaces, so a request with a
credential in it is found in a replay whatever key the replaying machine
holds: :class:`Scrubber` applies the same removal to the replay's question
before it is looked up. A replay gives the process a fixed placeholder for
each credential the night had and none for one it had not
(:func:`replay_credentials`), so it asks the questions the night asked.

After the run, :func:`scan_tape` reads the whole tape again with both layers,
over the same parts; a finding means something reached the disk without
passing the removal, and the recorder deletes the tape.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import gzip
import html
import importlib
import json
import os
import re
import threading
import zlib
from collections.abc import Iterable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote
from urllib.parse import quote_plus

from autoscout.model_client import CLAUDE_KEY_NAME
from autoscout.recorded_failure import BYTES_FIELD
from autoscout.secret_redaction import contains_secret
from autoscout.secret_redaction import redact_secrets

# A value shorter than this is not treated as a credential: it would be found
# by chance in ordinary text, and no key, token or password the run holds is so short.
MIN_KNOWN_CHARS = 8
# The manifest field that names the credentials a night had, never their values.
CREDENTIALS_FIELD = "credentials"
# What a response's cookie value is kept as: a request's cookies are not part
# of its question, so a replay needs none of them.
COOKIE_MARKER = "taped-removed"
# What a scan found, in the words of the workflow log; never the value.
FOUND_KNOWN_VALUE = "known_value"
FOUND_SHAPE = "pattern"
# The name a value learnt while the run runs is removed under (#1366).
PW_SUBSCRIBER_LINK = "pw_subscriber_link"


def marker(name: str) -> str:
    """What a removed credential is replaced by on the tape: fixed, and the same on every machine."""
    return f"[removed:{name}]"


def placeholder(name: str) -> str:
    """The value a replay gives the process for a credential the night had: shaped like a key, never a real one."""
    return f"autoscout-replay-{name}"


# -- The credentials a weekly run holds ------------------------------------------------


@dataclass(frozen=True)
class Credential:
    """One credential the weekly run reads: from the environment, or else from a key file.

    ``key_file`` names the module attribute that holds the key file's path, as
    ``(module, attribute)``; ``file_override`` an environment variable that
    names another key file instead.
    """

    name: str
    key_file: tuple[str, str] | None = None
    file_override: str = ""


# Every credential the weekly run process reads. The config names the PM and
# PW mailbox password and the agent extraction key by their variable; the
# test of this module checks that each name a config declares is here.
CREDENTIALS: tuple[Credential, ...] = (
    Credential(CLAUDE_KEY_NAME, ("autoscout.model_client", "CLAUDE_KEY_FILE")),
    Credential("OPENCODE_API_KEY", ("autoscout.model_client", "OPENCODE_KEY_FILE")),
    Credential("EXA_API_KEY", ("autoscout.model_client", "EXA_KEY_FILE")),
    Credential("DEEPSEEK_API_KEY", ("autoscout.pm_logline_description", "DEEPSEEK_KEY_FILE")),
    Credential("TYPESAFE_API_KEY", ("autoscout.jev_adapter", "JEV_API_KEY_FILE")),
    Credential("AUTOSCOUT_PM_IMAP_PASSWORD", ("autoscout.pm_mailbox", "PM_MAILBOX_KEY_FILE")),
    Credential(
        "AUTOSCOUT_HOUSEDB_TOKEN", ("autoscout.housedb_client", "HOUSEDB_ENV_FILE"), file_override="AUTOSCOUT_HOUSEDB_ENV_FILE"
    ),
    Credential("AUTOSCOUT_AGENT_EXTRACTION_API_KEY"),
    Credential("AUTOSCOUT_SEARCH_API_KEY"),
    Credential("AUTOSCOUT_NOTIFY_SMTP_PASSWORD"),
)

# Any other environment variable whose name says it holds a credential: the
# run inherits it, and a child process may print it.
_CREDENTIAL_NAME = re.compile(r"[A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|ACCESS_KEY|PRIVATE_KEY)")


def _key_file(credential: Credential, environ: Mapping[str, str]) -> Path | None:
    override = str(environ.get(credential.file_override, "")).strip() if credential.file_override else ""
    if override:
        return Path(override)
    if credential.key_file is None:
        return None
    module, attribute = credential.key_file
    try:
        return Path(getattr(importlib.import_module(module), attribute))
    except (ImportError, AttributeError, TypeError):
        return None


def _file_value(path: Path | None, name: str) -> str:
    """*name*'s value in the key file at *path*, read as the run's readers read it; empty when there is none."""
    if path is None:
        return ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return ""
    for line in lines:
        key, separator, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        if separator and key == name and value.strip():
            return value.strip().strip("'\"")
    return ""


def _values(credential: Credential, environ: Mapping[str, str]) -> list[str]:
    """Every value the run can hold for *credential*: the environment's and the key file's."""
    found = [
        str(environ.get(credential.name, "")).strip(),
        _file_value(_key_file(credential, environ), credential.name),
    ]
    return [value for value in dict.fromkeys(found) if value]


def held_names(environ: Mapping[str, str] | None = None) -> list[str]:
    """The names of the credentials of :data:`CREDENTIALS` this process holds a value for; never a value."""
    env = os.environ if environ is None else environ
    return sorted(credential.name for credential in CREDENTIALS if _values(credential, env))


def known_values(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Every credential value this process holds, by value, with the name it is removed under."""
    env = os.environ if environ is None else environ
    known: dict[str, str] = {}
    for name, value in env.items():
        if _CREDENTIAL_NAME.fullmatch(name) and value.strip():
            known.setdefault(value.strip(), name)
    for credential in CREDENTIALS:
        for value in _values(credential, env):
            known[value] = credential.name
    return known


# Values learnt while the run runs (#1366): kept in memory only, for the life of the process.
_HELD: dict[str, str] = {}
_HELD_LOCK = threading.Lock()
_HELD_VERSION = [0]


def hold(value: str, name: str) -> None:
    """Remove *value* from every tape this process writes from now on, under *name*."""
    value = str(value or "").strip()
    if len(value) < MIN_KNOWN_CHARS:
        return
    with _HELD_LOCK:
        if _HELD.get(value) != name:
            _HELD[value] = name
            _HELD_VERSION[0] += 1


# -- Removal ---------------------------------------------------------------------------


def _encodings(value: str) -> list[str]:
    """*value* as it is and as a URL, a form, a JSON string and HTML write it, longest first."""
    forms = {value, quote(value, safe=""), quote(value), quote_plus(value), json.dumps(value)[1:-1], html.escape(value)}
    return sorted(forms, key=len, reverse=True)


class Scrubber:
    """Removes credentials from what a tape stores, and finds any left; thread-safe.

    *known* maps each value to remove to the name its marker shows. The
    values :func:`hold` learns are removed too.
    """

    def __init__(self, known: Mapping[str, str] | None = None) -> None:
        self._own = {value: name for value, name in (known or {}).items() if len(value) >= MIN_KNOWN_CHARS}
        self._lock = threading.Lock()
        self._version = -1
        self._text: tuple[tuple[str, str], ...] = ()
        self._bytes: tuple[tuple[bytes, bytes], ...] = ()

    @classmethod
    def of_this_process(cls) -> Scrubber:
        """The credentials this process holds: what a night removes."""
        return cls(known_values())

    @classmethod
    def for_replay(cls, manifest: Mapping[str, Any]) -> Scrubber:
        """The placeholders a replay gives for the credentials the night had (:func:`replay_credentials`)."""
        return cls({placeholder(name): name for name in night_credentials(manifest)})

    def _pairs(self) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[bytes, bytes], ...]]:
        with _HELD_LOCK:
            version = _HELD_VERSION[0]
            held = dict(_HELD) if version != self._version else None
        with self._lock:
            if held is not None:
                known = {**held, **self._own}
                pairs = sorted(
                    ((form, marker(name)) for value, name in known.items() for form in _encodings(value)),
                    key=lambda pair: len(pair[0]),
                    reverse=True,
                )
                self._text = tuple(dict(pairs).items())
                self._bytes = tuple((form.encode("utf-8"), shown.encode("utf-8")) for form, shown in self._text)
                self._version = version
            return self._text, self._bytes

    # Text and bytes.

    def text(self, text: str, *, shapes: bool = True) -> str:
        """*text* without the known values and, with *shapes*, without anything shaped like a credential."""
        if not isinstance(text, str) or not text:
            return text
        for form, shown in self._pairs()[0]:
            if form in text:
                text = text.replace(form, shown)
        return redact_secrets(text) if shapes else text

    def data(self, data: bytes, *, shapes: bool = False) -> bytes:
        """*data* without the known values and, with *shapes*, without anything shaped like a credential."""
        for form, shown in self._pairs()[1]:
            if form in data:
                data = data.replace(form, shown)
        if shapes and data:
            data = redact_secrets(data.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")
        return data

    def structure(self, value: Any, *, shapes: bool) -> Any:
        """*value* with every string in it cleaned; the shape is kept."""
        if isinstance(value, str):
            return self.text(value, shapes=shapes)
        if isinstance(value, bytes | bytearray):
            return self.data(bytes(value), shapes=shapes)
        if isinstance(value, Mapping):
            data = _encoded(value)
            if data is not None:
                return {BYTES_FIELD: base64.b64encode(self.data(data, shapes=shapes)).decode("ascii")}
            return {key: self.structure(item, shapes=shapes) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.structure(item, shapes=shapes) for item in value]
        return value

    # What each kind of record keeps: the one place recording and replay share.

    def question(self, question: Any) -> Any:
        """A question as the tape keeps it and as a replay looks it up: what AutoScout sent, cleaned of both."""
        return self.structure(question, shapes=True)

    def answer(self, answer: Any) -> Any:
        """An answer (a model's, a saved result) as the tape keeps it: cleaned of the known values."""
        return self.structure(answer, shapes=False)

    def web_question(self, uri: str, body: bytes | None) -> tuple[str, bytes | None]:
        """A web request's URL and body as the tape keeps them and as a replay looks them up."""
        return self.text(uri), (body if body is None else self.data(body, shapes=True))

    def header(self, name: str, value: str) -> str:
        """A response header's value as the tape keeps it: seen with its name, as ``Name: value``."""
        line = f"{name}: "
        cleaned = self.text(line + value)
        return cleaned[len(line) :] if cleaned.startswith(line) else self.text(value)

    # Finding.

    def known_in(self, data: bytes) -> bool:
        """Whether *data* holds any known value, in any of its encodings."""
        return any(form in data for form, _shown in self._pairs()[1])

    def found_in(self, text: str | bytes, *, shapes: bool) -> str | None:
        """What *text* holds that must not be stored: :data:`FOUND_KNOWN_VALUE`, :data:`FOUND_SHAPE` or ``None``."""
        data = text if isinstance(text, bytes) else text.encode("utf-8", "surrogateescape")
        if self.known_in(data):
            return FOUND_KNOWN_VALUE
        if shapes and contains_secret(data.decode("utf-8", "surrogateescape")):
            return FOUND_SHAPE
        return None


# -- The scan after the run --------------------------------------------------------------


def _encoded(value: Mapping[str, Any]) -> bytes | None:
    """The bytes a failure record keeps in *value* in base64 (#1365), or ``None`` when *value* is not such bytes."""
    if set(value) != {BYTES_FIELD} or not isinstance(value[BYTES_FIELD], str):
        return None
    try:
        return base64.b64decode(value[BYTES_FIELD], validate=True)
    except (binascii.Error, ValueError):
        return None


def encoded_bytes(value: Any) -> Iterator[bytes]:
    """Every run of bytes *value* keeps in base64, decoded: a search of the stored text cannot see into them."""
    if isinstance(value, Mapping):
        data = _encoded(value)
        if data is not None:
            yield data
            return
        for item in value.values():
            yield from encoded_bytes(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from encoded_bytes(item)


def leaves(value: Any) -> Iterator[str]:
    """Every string in *value*, each alone, as :meth:`Scrubber.structure` cleans it: keys are not read."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from leaves(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from leaves(item)


@dataclass(frozen=True)
class ScanFinding:
    """What the scan found, and in which file of the tape; never the value."""

    path: str
    found: str

    def detail(self) -> dict[str, str]:
        return {"file": self.path, "found": self.found}


def readable_bytes(path: Path) -> bytes:
    """*path*'s content, decompressed when it is gzip; as much as can be read of a stream a dying start cut short."""
    data = path.read_bytes()
    if data[:2] != b"\x1f\x8b":
        return data
    try:
        return gzip.decompress(data)
    except (OSError, EOFError, zlib.error):
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            return decompressor.decompress(data)
        except zlib.error:
            return b""


# How much of a body a site sent compressed the scan decodes; a body that would inflate further is read up to this.
INNER_LAYER_LIMIT = 128 * 1024 * 1024


def inner_layer(data: bytes) -> bytes | None:
    """*data* decoded once more when it is itself gzip or zlib data, as a body a site sent compressed is.

    Only one layer is decoded, and at most :data:`INNER_LAYER_LIMIT` bytes of
    it; ``None`` when *data* is neither or does not decode, which is no
    failure: it is then read as it is.
    """
    if data[:2] == b"\x1f\x8b":
        wbits = 16 + zlib.MAX_WBITS
    elif len(data) >= 2 and data[0] & 0x0F == 8 and (data[0] << 8 | data[1]) % 31 == 0:
        wbits = zlib.MAX_WBITS
    else:
        return None
    try:
        return zlib.decompressobj(wbits).decompress(data, INNER_LAYER_LIMIT)
    except zlib.error:
        return None


def scan_tape(directory: Path, scrubber: Scrubber) -> ScanFinding | None:
    """The first thing on the tape in *directory* that must not be there; ``None`` when there is none.

    Every file is read, decompressed, for the known values, and a body a
    site sent gzip- or zlib-compressed is decoded once more (:func:`inner_layer`); what AutoScout
    sent (each request's URL and body, each model question, the manifest) and
    the response headers are also read for credential shapes, the parts
    :func:`scanned_parts` gives. Raises ``OSError`` or ``ValueError`` when a
    file cannot be read: the caller then treats the tape as unscanned.
    """
    for path in sorted(_files(directory)):
        data = readable_bytes(path)
        inner = inner_layer(data)
        if scrubber.known_in(data) or (inner is not None and scrubber.known_in(inner)):
            return ScanFinding(path.relative_to(directory).as_posix(), FOUND_KNOWN_VALUE)
    for relative, part, shapes in scanned_parts(directory):
        found = scrubber.found_in(part, shapes=shapes)
        if found is not None:
            return ScanFinding(relative, found)
    return None


def scan_manifest(directory: Path, scrubber: Scrubber) -> ScanFinding | None:
    """:func:`scan_tape` of the manifest alone: what a start writes after the full scan."""
    from autoscout.run_tape import MANIFEST_FILE

    found = scrubber.found_in((directory / MANIFEST_FILE).read_bytes(), shapes=True)
    return None if found is None else ScanFinding(MANIFEST_FILE, found)


def _files(directory: Path) -> Iterator[Path]:
    """Every file under *directory*; a symbolic link is never followed."""
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                yield from _files(Path(entry.path))
            elif entry.is_file(follow_symlinks=False):
                yield Path(entry.path)


def scanned_parts(directory: Path) -> Iterable[tuple[str, str | bytes, bool]]:
    """The parts of the tape in *directory* the scan reads one by one, by file, and whether for shapes too.

    What AutoScout sent and the response headers are read for shapes; the
    bytes a failure record keeps in base64 are read for the known values,
    which the search of each whole file cannot see in them.
    """
    from autoscout.run_tape import scanned_parts as stream_parts
    from autoscout.web_tape import scanned_parts as web_parts

    yield from stream_parts(directory)
    yield from web_parts(directory)


# -- A replay's credentials ---------------------------------------------------------------


def night_credentials(manifest: Mapping[str, Any]) -> list[str]:
    """The credentials a night's manifest says it had; none for a tape that does not say."""
    names = manifest.get(CREDENTIALS_FIELD) if isinstance(manifest, Mapping) else None
    known = {credential.name for credential in CREDENTIALS}
    return sorted({str(name) for name in names if str(name) in known}) if isinstance(names, list) else []


@contextlib.contextmanager
def replay_credentials(names: Sequence[str], directory: Path) -> Iterator[None]:
    """Give the process, while the block runs, a placeholder for each credential in *names* and none for any other.

    Each credential of :data:`CREDENTIALS` is set in the environment or
    unset, and each key file is one written under *directory* holding only
    the placeholders, so the replay reads neither this machine's credentials
    nor the night's. Everything is put back when the block ends.
    """
    had = set(names)
    directory.mkdir(parents=True, exist_ok=True)
    environment: dict[str, str | None] = {}
    files: dict[tuple[str, str], Path] = {}
    lines: dict[Path, str] = {}
    for credential in CREDENTIALS:
        held = credential.name in had
        environment[credential.name] = placeholder(credential.name) if held else None
        if credential.key_file is None:
            continue
        path = files.setdefault(credential.key_file, directory / f"key-file-{len(files) + 1}.env")
        lines[path] = lines.get(path, "") + (f"{credential.name}={placeholder(credential.name)}\n" if held else "")
        if credential.file_override:
            environment[credential.file_override] = str(path)
    for path, text in lines.items():
        path.write_text(text, encoding="utf-8")
    owners = [(importlib.import_module(module), attribute, path) for (module, attribute), path in files.items()]
    saved_environment = {name: os.environ.get(name) for name in environment}
    saved_attributes = [(owner, attribute, getattr(owner, attribute)) for owner, attribute, _path in owners]
    try:
        for owner, attribute, path in owners:
            setattr(owner, attribute, path)
        _set_environment(environment)
        yield
    finally:
        _set_environment(saved_environment)
        for owner, attribute, original in saved_attributes:
            setattr(owner, attribute, original)


def _set_environment(values: Mapping[str, str | None]) -> None:
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def shown(text: str) -> str:
    """*text* as a replay prints it: without this machine's credentials or anything shaped like one."""
    return Scrubber.of_this_process().text(str(text))


__all__ = [
    "COOKIE_MARKER",
    "CREDENTIALS",
    "CREDENTIALS_FIELD",
    "FOUND_KNOWN_VALUE",
    "FOUND_SHAPE",
    "MIN_KNOWN_CHARS",
    "PW_SUBSCRIBER_LINK",
    "Credential",
    "ScanFinding",
    "Scrubber",
    "held_names",
    "hold",
    "known_values",
    "leaves",
    "marker",
    "night_credentials",
    "placeholder",
    "readable_bytes",
    "replay_credentials",
    "scan_manifest",
    "scan_tape",
    "scanned_parts",
    "shown",
]

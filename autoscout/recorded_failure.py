"""A failure the night met, kept on its Run Tape and raised again in a Night Replay (#1365).

Failures are answers: a request that raised on the night raises in the replay
too, as the same failure. "The same" means the caller cannot tell: the
exception is of the same real class, with the same arguments, the same
attributes the callers read (an ``errno``, a ``URLError``'s ``reason``, an
``IncompleteRead``'s ``partial``) and the same message.

This module is the one place that turns an exception into a record
(:func:`failure_record`) and a record back into an exception
(:func:`raised_again`). The web tape, the model calls and the saved lookups
of #1368 all go through it.

A record names the exception's class by its module and qualified name, and
keeps its arguments and its plain attributes as JSON values: a string, a
number, ``None``, a list, a mapping with string keys (a collector failure's
debug metadata, #1422), bytes (in base64) and a nested exception (a
``URLError``'s reason). Every string is passed through
:func:`autoscout.secret_redaction.redact_secrets` before it is kept, so a
token in a URL or a message never reaches a tape; #1366 owns the rest of the
secret removal.

An exception is recordable only when it comes back as the same failure: its
class is an ``Exception`` of a module this module may import (the standard
library's network, process and database modules, and AutoScout's own), and
rebuilding the record gives the same class and the same message (after
redaction). :func:`failure_record` checks this when it records, so a failure
that would not come back the same is never recorded: it raises
:class:`UnrecordableFailure`, and the recorder leaves the tape incomplete
instead. A ``BaseException`` that is not an ``Exception`` (an interrupt, a
Tape Miss) is never recorded.
"""

from __future__ import annotations

import base64
import builtins
import importlib
from collections.abc import Mapping
from typing import Any

from autoscout.secret_redaction import redact_secrets

# The modules whose exceptions a tape may name; anything else is not recordable.
RECORDABLE_MODULES = frozenset({"builtins", "socket", "ssl", "http.client", "urllib.error", "subprocess", "sqlite3"})
_OWN_PACKAGE = "autoscout"
# The attributes of an ``OSError`` that are not in its ``__dict__``.
_OS_ERROR_ATTRIBUTES = ("errno", "strerror", "filename", "filename2")
# How a record keeps bytes; the Run Tape's secret removal reads them by this key (#1366).
BYTES_FIELD = "$bytes"
_TUPLE = "$tuple"
# A mapping with string keys; the scan reads its keys too (``dict_keys``).
_DICT = "$dict"
_EXCEPTION = "$exception"
# A nested exception deeper than this is not recordable.
_MAX_DEPTH = 4
_UNSET = object()


class UnrecordableFailure(Exception):
    """An exception that would not come back from a tape as the same failure."""


def recordable_module(module: str) -> bool:
    """Whether a tape may name an exception class of *module*."""
    return module in RECORDABLE_MODULES or module == _OWN_PACKAGE or module.startswith(f"{_OWN_PACKAGE}.")


def failure_record(exc: BaseException) -> dict[str, Any]:
    """The record of *exc*, checked to come back as the same failure; raises :class:`UnrecordableFailure`."""
    record = _record(exc, 0)
    try:
        again = raised_again(record)
    except Exception as error:
        raise UnrecordableFailure(f"{type(exc).__name__} cannot be rebuilt: {type(error).__name__}") from error
    if type(again) is not type(exc) or str(again) != redact_secrets(str(exc)):
        raise UnrecordableFailure(f"{type(exc).__name__} does not come back as the same failure")
    return record


def dict_keys(value: Any) -> list[str]:
    """Every key of a mapping a record keeps (``$dict``), however deep: the scan reads them as it reads values."""
    found: list[str] = []
    if isinstance(value, Mapping):
        inner = value.get(_DICT) if set(value) == {_DICT} else None
        if isinstance(inner, Mapping):
            found += [str(key) for key in inner]
        for item in value.values():
            found += dict_keys(item)
    elif isinstance(value, list | tuple):
        for item in value:
            found += dict_keys(item)
    return found


def failure_record_or_name(exc: BaseException) -> dict[str, Any] | str:
    """The record of *exc*, or only its class name when it is not recordable (#1368's saved lookups)."""
    try:
        return failure_record(exc)
    except UnrecordableFailure:
        return type(exc).__name__


def _record(exc: BaseException, depth: int) -> dict[str, Any]:
    kind = type(exc)
    if depth > _MAX_DEPTH or not isinstance(exc, Exception) or not recordable_module(kind.__module__):
        raise UnrecordableFailure(f"{kind.__module__}.{kind.__qualname__} is not recordable")
    attributes: dict[str, Any] = {}
    if isinstance(exc, OSError):
        attributes.update({name: getattr(exc, name) for name in _OS_ERROR_ATTRIBUTES})
    attributes.update({name: value for name, value in vars(exc).items() if not name.startswith("_")})
    return {
        "class": f"{kind.__module__}:{kind.__qualname__}",
        "args": [_kept(value, depth) for value in exc.args],
        "attributes": {name: _kept(value, depth) for name, value in sorted(attributes.items())},
        "message": redact_secrets(str(exc)),
    }


def _kept(value: Any, depth: int) -> Any:
    """*value* as a record keeps it; raises :class:`UnrecordableFailure` for a value it cannot keep."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, bytes | bytearray):
        return {BYTES_FIELD: base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, list):
        return [_kept(item, depth) for item in value]
    if isinstance(value, tuple):
        return {_TUPLE: [_kept(item, depth) for item in value]}
    if isinstance(value, BaseException):
        return {_EXCEPTION: _record(value, depth + 1)}
    if isinstance(value, Mapping) and all(isinstance(key, str) for key in value):
        # A key is redacted as a string value is: keys too may carry what a message carries.
        kept = {redact_secrets(key): _kept(item, depth) for key, item in value.items()}
        if len(kept) != len(value):
            # Two keys redact to one: a value would be lost, so the mapping cannot be kept.
            raise UnrecordableFailure("two keys of a mapping are the same once redacted")
        return {_DICT: kept}
    raise UnrecordableFailure(f"a value of type {type(value).__name__} cannot be kept")


def _restored(value: Any) -> Any:
    if isinstance(value, list):
        return [_restored(item) for item in value]
    if isinstance(value, Mapping):
        if set(value) == {BYTES_FIELD}:
            return base64.b64decode(str(value[BYTES_FIELD]))
        if set(value) == {_TUPLE}:
            return tuple(_restored(item) for item in value[_TUPLE])
        if set(value) == {_EXCEPTION}:
            return raised_again(value[_EXCEPTION])
        if set(value) == {_DICT} and isinstance(value[_DICT], Mapping):
            return {str(key): _restored(item) for key, item in value[_DICT].items()}
        raise ValueError("a recorded failure holds an object it cannot restore")
    return value


def raised_again(record: Mapping[str, Any] | str) -> Exception:
    """The exception *record* describes, for a replay to raise where the night met it.

    A bare class name (a saved lookup's failure that was not recordable, #1368)
    comes back as a stand-in of that name: the callers that read only the
    class name see the same, an ``except`` of the real class would not.
    """
    if isinstance(record, str):
        return _stand_in(record)
    kind = _recorded_class(str(record.get("class", "")))
    args = tuple(_restored(value) for value in record.get("args") or [])
    try:
        exc = kind(*args)
    except Exception:
        # A class whose constructor takes other arguments than its ``args`` (``json.JSONDecodeError``).
        exc = kind.__new__(kind)
        exc.args = args
    for name, value in (record.get("attributes") or {}).items():
        restored = _restored(value)
        # Set only where the constructor did not already: setting an ``OSError``'s ``errno`` changes its message.
        if getattr(exc, str(name), _UNSET) == restored:
            continue
        try:
            setattr(exc, str(name), restored)
        except (AttributeError, TypeError):
            pass
    return exc


def _recorded_class(name: str) -> type[Exception]:
    module, _, qualified = name.partition(":")
    if not qualified or not recordable_module(module):
        raise ValueError(f"a recorded failure names a class this code does not raise: {name!r}")
    found: Any = builtins if module == "builtins" else importlib.import_module(module)
    for part in qualified.split("."):
        found = getattr(found, part)
    if not isinstance(found, type) or not issubclass(found, Exception):
        raise ValueError(f"a recorded failure names something that is not an exception: {name!r}")
    return found


def _stand_in(name: str) -> Exception:
    kind: type[Exception] = type(name if name.isidentifier() else "Exception", (Exception,), {})
    return kind("raised on the night")


__all__ = [
    "RECORDABLE_MODULES",
    "UnrecordableFailure",
    "dict_keys",
    "failure_record",
    "failure_record_or_name",
    "raised_again",
    "recordable_module",
]

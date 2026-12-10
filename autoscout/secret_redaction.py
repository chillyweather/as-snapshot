"""Recognize and redact credential-shaped strings before they are persisted.

This module is deliberately narrow and pattern-based (issues #287, #1213): it
exists to catch recognizable credential *formats* regardless of whether the
generic key-name sanitizer elsewhere in the codebase (which drops dict
keys/values containing words like "token" or "secret") happens to recognize
the surrounding context. Recognized:

- prefixed keys: Figma personal access tokens (``figd_``), GitHub tokens
  (``github_pat_``, ``ghp_``...), Anthropic keys (``sk-ant-``), OpenAI-style
  keys (``sk-``), AWS access key IDs (``AKIA``), Slack tokens (``xox?-``);
- ``Bearer`` tokens;
- assignments (``name=value`` or ``name: value``) whose name is
  ``token``, ``api_key``, ``secret_key``, ``access_key``, ``secret``,
  ``password``, ``passwd``, ``pwd``, ``access_token``, ``refresh_token``,
  ``auth_token``, ``id_token``, ``client_secret`` or ``app_password`` (any
  case), or an upper-case environment-style name ending in ``TOKEN``,
  ``SECRET``, ``PASSWORD`` or ``API_KEY`` (``GITHUB_TOKEN``,
  ``PM_IMAP_PASSWORD``). The value is a compact JWT or JWE, or a run of 16 or
  more key characters. After ``app_password`` (or ``app-password``, any case)
  or an upper-case name ending in ``PASSWORD`` with an underscore before it
  (``PM_IMAP_PASSWORD``, ``SMTP_PASSWORD``), the value may also be an app
  password: four space-separated groups of four lower-case letters that end
  the field. A bare ``password`` label never takes that shape, since four
  short words after it ("Password: mind your caps lock") are prose as often
  as not. Quotes and whitespace
  around the separator may be plain or JSON-escaped, and a name may start
  right after an escaped line break, so an assignment inside a ``json.dumps``
  string, encoded once or twice, is recognized. An assignment inside another
  assignment's value is recognized too.

Patterns are kept conservative on purpose: a bare 64-character sha256 hex
digest (e.g. ``capture_sha256``) or a normal URL must never be redacted, and
page tokens in captured HTML (``data-csrf-token``, ``formy_form_token``,
``zon_facebook_client_token``, ``data-CSRF_TOKEN``) are not credentials and
stay unflagged. A lower-case name never counts as the tail of a longer
underscored name. It, or an upper-case name, may be the tail of a hyphenated
name (an HTTP header such as ``X-Auth-Token``, ``db-password``), unless the
whole name is a page-token name: it starts with ``data-`` or ``aria-``, or
contains ``csrf`` or ``xsrf``, in any letter case.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from re import Pattern
from typing import Any
from typing import NamedTuple

# An assignment is a credential name, a separator and a value. Every name
# position is tried, also inside another assignment's value, so a nested
# assignment (``PASSWORD: "PM_IMAP_PASSWORD=..."``) is found; the spans are
# merged afterwards. The scan stays linear: the head after a name is short, a
# JWT scan stops at the next separator, and the end of a run of key characters
# is computed once per run (``_RunEnds``), not once per name inside it.
#
# Escaped whitespace is a JSON escape of a whitespace character: ``\n``,
# ``\r``, ``\t``, ``\f``, or a ``\uXXXX`` escape of one (``json.dumps`` writes
# a form feed as ``\f`` and a no-break space as ``\u00a0``), after one or more
# backslashes. The same definition holds around the separator and before a
# name or a prefixed key.
_U_SPACE_HEX = r"(?:000[9a-dA-D]|001[c-fC-F]|0020|0085|00[aA]0|1680|200[0-9aA]|202[89fF]|205[fF]|3000)"
_ESCAPE_BODY = r"(?:[nrtf]|u" + _U_SPACE_HEX + ")"
_ESCAPE_BODY_PATTERN = re.compile(_ESCAPE_BODY)
# Around the separator a quote may appear, written plainly or JSON-escaped
# with one or more backslashes (a backslash and a quote after one
# ``json.dumps``, three backslashes and a quote after two), and whitespace may
# be Unicode or escaped, so a credential inside an encoded string is still
# recognized. Quotes and whitespace are outside the value and are preserved.
_QUOTE = r"(?:\\*['\"])?"
_SPACE = r"(?:\s|\\+" + _ESCAPE_BODY + ")"
_HEAD = re.compile(_QUOTE + _SPACE + r"*[:=]" + _SPACE + r"*" + _QUOTE)
# The value is, in order of preference: a compact JWT or JWE (three to five
# base64url segments joined by periods, starting with ``eyJ``, the encoding of
# ``{"``; a segment after the first may be empty, as the key segment of a JWE
# with ``alg=dir`` is; the whole token goes), an app password when the name
# admits one (the ``app`` group matched and, for an upper-case name, the
# name has an underscore before ``PASSWORD``), or a run of 16 or more key
# characters. The ``eyJ`` start keeps
# dotted page code such as ``var token = window.a.b`` out.
_JWT = re.compile(r"eyJ[A-Za-z0-9_\-]+(?:\.[A-Za-z0-9_\-]*){2,4}")
# An app password is four groups of four lower-case letters separated by
# single spaces, and the field must end after the fourth group: end of text, a
# closing quote (plain or JSON-escaped), a line break (real or JSON-escaped),
# or a comma, semicolon or closing bracket. A space and another word means
# prose ("Password: this will take some time"), not an app password.
_APP_PASSWORD = re.compile(r"[a-z]{4}(?: [a-z]{4}){3}(?=\Z|\\*['\"]|\\+[nr]|[\r\n,;)\]}])")
_KEY_RUN = re.compile(r"[A-Za-z0-9+/=_\-]*")
_MIN_KEY_RUN = 16
# A credential name may be the tail of a longer hyphenated name, as in an HTTP
# header (``X-Auth-Token``) or a config key (``db-password``). The whole name
# is the run of letters, digits, hyphens and underscores that ends at the
# credential name (after escaped whitespace, if one comes first). It is
# a page-token name, not a credential name, when it starts with ``data-`` or
# ``aria-`` (an HTML attribute) or contains ``csrf`` or ``xsrf``, in any
# letter case: ``data-client_secret``, ``x-csrf-token``, ``CSRF_TOKEN``.
_WHOLE_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
_PAGE_ATTRIBUTE_PREFIXES = ("data-", "aria-")
_PAGE_TOKEN_MARKERS = ("csrf", "xsrf")
# Lower-case names, matched in any ASCII case and written as a trie in ASCII
# mode (the mode is scoped to the name, so the separator's ``\s`` keeps its
# Unicode meaning): the committed run directory is tens of megabytes and the
# name search is tried at every position of it.
_LOWER_NAME = (
    r"(?P<name>(?ai:token"
    r"|a(?:pi[_-]?key|ccess(?:[_-]?key|_token)|uth_token)"
    r"|secret(?:[_-]?key)?|refresh_token|id_token|client_secret"
    r"|(?P<app>app[_-]password)|pass(?:word|wd)|pwd))(?![A-Za-z0-9_])"
)
# Environment-style names are upper case only (case-sensitive), so lower-case
# page tokens never match this rule. The search finds the name's suffix;
# ``_env_name_starts_cleanly`` then checks the whole name. Every branch starts
# with a plain letter (``P(?P<app>ASSWORD)``, not ``(?P<app>PASSWORD)``) so the
# regex engine can skip to the suffix's first letter, five times faster.
_ENV_NAME = r"(?P<name>TOKEN|SECRET|API_KEY|P(?P<app>ASSWORD))(?![A-Za-z0-9_])"
_ENV_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_LOWER_CASE = frozenset("abcdefghijklmnopqrstuvwxyz")


def _env_name_starts_cleanly(text: str, suffix_start: int) -> bool:
    """Whether the name ending in ``suffix_start``'s suffix is wholly ``[A-Z0-9_]``.

    The name starts after a character that cannot be part of it (a hyphen
    included: ``_WholeNames`` judges hyphenated names), or right after
    escaped whitespace, whose last letters or hex digits the walk back may
    have taken for the name's first characters.
    """
    start = suffix_start
    while start > 0 and text[start - 1] in _ENV_NAME_CHARS:
        start -= 1
    if start == 0:
        return True
    if text[start - 1] not in _LOWER_CASE:
        return True
    return _escape_ends_in(text, start, min(start + 4, suffix_start))


def _env_name_has_underscore(text: str, suffix_start: int) -> bool:
    """Whether the upper-case name ending at ``suffix_start``'s suffix has an underscore."""
    start = suffix_start
    while start > 0 and text[start - 1] in _ENV_NAME_CHARS:
        if text[start - 1] == "_":
            return True
        start -= 1
    return False


def _escape_ends_in(text: str, low: int, high: int) -> bool:
    """Whether escaped whitespace ends at a position from ``low`` to ``high``."""
    for backslash in range(max(0, low - 6), high):
        if text[backslash] == "\\":
            body = _ESCAPE_BODY_PATTERN.match(text, backslash + 1)
            if body is not None and low <= body.end() <= high:
                return True
    return False


class _WholeNames:
    """Judge the whole name each credential name ends, each character once.

    Names are judged at increasing positions. The walk back from a name stops
    at the previous name's position; when the run reaches it, the previous
    whole name's start and markers carry over, so names inside one long
    hyphenated run cost no rescan.
    """

    def __init__(self, text: str) -> None:
        self._text = text
        self._position = 0
        self._start = 0
        self._marked = False

    def is_page_token(self, name_start: int) -> bool:
        text = self._text
        floor = self._position
        start = name_start
        while start > floor and text[start - 1] in _WHOLE_NAME_CHARS:
            start -= 1
        if start == floor:
            start = self._start
            searched_from = max(start, floor - 3)
            marked = self._marked
        else:
            searched_from = start
            marked = False
        tail = text[searched_from:name_start].lower()
        marked = marked or any(marker in tail for marker in _PAGE_TOKEN_MARKERS)
        self._position, self._start, self._marked = name_start, start, marked
        if 0 < start < name_start and text[start - 1] == "\\":
            escape = _ESCAPE_BODY_PATTERN.match(text, start)
            if escape is not None and escape.end() <= name_start:
                start = escape.end()
        return marked or text[start : start + 5].lower() in _PAGE_ATTRIBUTE_PREFIXES


class _NameRule(NamedTuple):
    """Where credential names start; the match's ``name`` group is the name.

    ``check`` must hold for the name; with ``page_check``, the whole name must
    not be a page-token name either. A name whose ``app`` group matched may
    take an app password as its value, when ``app_password_check`` (if set)
    holds too.
    """

    finder: Pattern[str]
    check: Callable[[str, int], bool] | None = None
    page_check: bool = False
    app_password_check: Callable[[str, int], bool] | None = None


# A name starts at a word boundary, or right after escaped whitespace:
# multi-line stderr passed through ``json.dumps`` puts the next line's first
# name right after the escape letter. Without the backslash, ``ntoken`` stays
# one word. The two lower-case starts are two rules because each alone is fast to search for
# (``\b`` and a literal backslash); one pattern with both is twice as slow.
_NAME_RULES: tuple[_NameRule, ...] = (
    _NameRule(re.compile(r"(?a:\b)" + _LOWER_NAME), page_check=True),
    # After escaped whitespace the whole name is the credential name alone.
    _NameRule(re.compile(r"\\" + _ESCAPE_BODY + _LOWER_NAME)),
    _NameRule(
        re.compile(_ENV_NAME),
        _env_name_starts_cleanly,
        page_check=True,
        app_password_check=_env_name_has_underscore,
    ),
)


class _RunEnds:
    """Ends of runs of key characters, each run scanned once.

    Values are looked up at increasing positions; a position inside the last
    scanned run shares its end, so names inside one long run cost no rescan.
    """

    def __init__(self, text: str) -> None:
        self._text = text
        self._start = 0
        self._end = 0

    def end(self, position: int) -> int:
        if not self._start <= position < self._end:
            self._start = position
            self._end = _KEY_RUN.match(self._text, position).end()  # type: ignore[union-attr]
        return self._end


def _value_end(text: str, start: int, app_password_allowed: bool, runs: _RunEnds) -> int | None:
    jwt = _JWT.match(text, start)
    if jwt is not None:
        return jwt.end()
    if app_password_allowed:
        app_password = _APP_PASSWORD.match(text, start)
        if app_password is not None:
            return app_password.end()
    end = runs.end(start)
    return end if end - start >= _MIN_KEY_RUN else None


def _assignment_values(text: str) -> Iterator[tuple[int, int]]:
    """Yield the value span of every assignment in ``text``, nested ones too."""
    for rule in _NAME_RULES:
        runs = _RunEnds(text)
        whole_names = _WholeNames(text)
        position = 0
        while (name := rule.finder.search(text, position)) is not None:
            position = name.end()
            if rule.check is not None and not rule.check(text, name.start("name")):
                continue
            if rule.page_check and whole_names.is_page_token(name.start("name")):
                continue
            head = _HEAD.match(text, name.end())
            if head is None:
                continue
            app_password = name.group("app") is not None and (
                rule.app_password_check is None or rule.app_password_check(text, name.start("name"))
            )
            end = _value_end(text, head.end(), app_password, runs)
            if end is not None:
                yield head.end(), end


class _Rule(NamedTuple):
    """One prefixed or ``Bearer`` credential shape.

    ``group`` is 0 when the entire match is the secret; otherwise it names the
    capture group holding just the secret value, so surrounding non-secret
    context (a "Bearer " prefix) is preserved in the output.
    """

    kind: str
    pattern: Pattern[str]
    group: int


_ASSIGNMENT_KIND = "credential_assignment"
# Patterns that start with a literal (``sk-``, ``sk-ant-``) put their
# lookbehind after it, so the engine can skip ahead to the literal. Like a
# name, such a key may follow a JSON-escaped line break or tab.
_RULES: tuple[_Rule, ...] = (
    _Rule("figma_pat", re.compile(r"figd_[A-Za-z0-9_-]{20,}"), 0),
    _Rule("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), 0),
    _Rule("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{36,255}"), 0),
    # Anthropic keys ("sk-ant-api03-...") carry hyphens inside the body, so
    # they get their own prefix rule ahead of the hyphen-free OpenAI one.
    _Rule(
        "anthropic_key",
        re.compile(
            r"sk-ant-(?:(?<![A-Za-z0-9]sk-ant-)|(?<=\\[nrtf]sk-ant-)|(?<=\\u" + _U_SPACE_HEX + r"sk-ant-))"
            r"[A-Za-z0-9_-]{20,}"
        ),
        0,
    ),
    # Real OpenAI-style keys are "sk-" (optionally "sk-proj-"/"sk-admin-"/
    # "sk-svcacct-") followed by a long run WITHOUT hyphens. The lookbehind
    # and the hyphen-free body keep hyphenated prose/URL slugs such as
    # ".../high-risk-by-author-name" from matching.
    _Rule(
        "openai_key",
        re.compile(
            r"sk-(?:(?<![A-Za-z0-9]sk-)|(?<=\\[nrtf]sk-)|(?<=\\u" + _U_SPACE_HEX + r"sk-))"
            r"(?:proj-|admin-|svcacct-)?[A-Za-z0-9_]{20,}"
        ),
        0,
    ),
    _Rule("aws_access_key_id", re.compile(r"AKIA[0-9A-Z]{16}"), 0),
    _Rule("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"), 0),
    # The value set includes ".", so a bearer JWT is redacted whole. The
    # pattern is ``(?i)\bBearer\s+...`` written to start with ``[Bb]`` and a
    # lookbehind for the word boundary, so the regex engine can skip to it.
    _Rule("bearer_token", re.compile(r"[Bb](?<!\w[Bb])(?i:earer)\s+([A-Za-z0-9\-_.=]{20,})"), 1),
)


def _secret_spans(text: str) -> list[tuple[int, int, str]]:
    """Return the secret spans of every rule in ``text``, overlaps merged.

    All rules run on the original text, so one rule's marker never hides
    another rule's match. Overlapping spans merge into one, named after the
    span that starts first (the longest of those, then the earlier rule): an
    assignment value that holds a prefixed key, or another assignment, is
    redacted whole.
    """
    found = [(*match.span(rule.group), rule.kind) for rule in _RULES for match in rule.pattern.finditer(text)]
    found += [(start, end, _ASSIGNMENT_KIND) for start, end in _assignment_values(text)]
    found.sort(key=lambda span: (span[0], -span[1]))
    merged: list[tuple[int, int, str]] = []
    for start, end, kind in found:
        if merged and start < merged[-1][1]:
            last_start, last_end, last_kind = merged[-1]
            merged[-1] = (last_start, max(last_end, end), last_kind)
        else:
            merged.append((start, end, kind))
    return merged


def redact_secrets(text: str) -> str:
    """Replace recognizable credential shapes in ``text`` with markers.

    Non-secret surrounding context (assignment key names, "Bearer " prefix,
    quoting) is preserved so failure diagnostics remain useful.
    """
    if not isinstance(text, str) or not text:
        return text
    pieces: list[str] = []
    copied = 0
    for start, end, kind in _secret_spans(text):
        pieces.append(text[copied:start])
        pieces.append(f"[REDACTED:{kind}]")
        copied = end
    if not pieces:
        return text
    pieces.append(text[copied:])
    return "".join(pieces)


def contains_secret(text: str) -> bool:
    """Return True if ``text`` contains any recognizable credential shape."""
    if not isinstance(text, str) or not text:
        return False
    if any(rule.pattern.search(text) is not None for rule in _RULES):
        return True
    return next(_assignment_values(text), None) is not None


def redact_structure(value: Any) -> Any:
    """Recursively redact strings nested inside dicts/lists/tuples.

    Non-string, non-container leaves (numbers, bools, None) pass through
    unchanged. The input's shape (dict/list/tuple) is preserved.
    """
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        return {key: redact_structure(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(redact_structure(item) for item in value)
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [redact_structure(item) for item in value]
    return value

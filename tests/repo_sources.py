"""Reading the repository's Python sources for the tests that scan them (#1341).

Parsing a file is the floor of every such scan: ``ast.parse`` over the test
files alone costs several CPU-seconds. A scan that looks for a string or a
name can skip a file whose text provably cannot hold it. ``may_hold_string``
and ``may_name`` answer that question conservatively: ``False`` only when no
string literal, or no identifier, in the file can be the one sought, so a
scan that skips those files finds exactly what the full scan finds.

``source_text`` and ``source_tree`` keep each file's text and tree for the
process, so two scans in one worker read and parse a file once.
"""

from __future__ import annotations

import ast
import functools
import re
import sys
import unicodedata
from pathlib import Path

# A quote that opens or closes a string literal, triple quotes first.
_QUOTE = r"(?:\"\"\"|'''|\"|')"
# The string prefixes: r, u, b, f, t (template strings, Python 3.14) and their
# two-letter combinations, in either case and order. Pairs Python rejects (such
# as "ub" or "ft") are accepted too: matching too many sends a file to the
# parse, matching too few would skip one that holds the value.
_PREFIX = r"[rRuUbBfFtT]{0,2}"
# A backslash at the end of a line: "\n", "\r\n" or a lone "\r", which Python
# reads alike. Inside a literal it joins the literal's two lines; between
# literals it joins the two lines of the statement.
_CONTINUATION = r"\\(?:\r\n?|\n)"
# A literal whose value is empty: nothing between its quotes, or only
# continuations, which add nothing to the value.
_EMPTY_LITERAL = (
    _PREFIX
    + r"(?:"
    + "|".join(quote + "(?:" + _CONTINUATION + ")*" + quote for quote in (r"\"\"\"", "'''", r"\"", "'"))
    + r")"
)
# A junction is where Python joins two pieces of text into one value: a
# continuation inside a literal, or the end of one literal and the start of
# the next with only whitespace, comments, continuations and empty literals
# between them. Junctions that follow each other (a literal that ends in a
# continuation, then the next literal) are one junction.
_JUNCTION = (
    r"(?:"
    + _CONTINUATION
    + "|"
    + _QUOTE
    + r"(?:\s|#[^\r\n]*|"
    + _CONTINUATION
    + "|"
    + _EMPTY_LITERAL
    + r")*"
    + _PREFIX
    + _QUOTE
    + r")+"
)
# A junction ends at the first character of the literal it opens, unless that
# character could continue the junction. The search cannot tell those apart,
# so a needle holding one is left to the parse.
_JUNCTION_CHARACTERS = frozenset("\"'\\")
# Every junction starts at a quote or a backslash; the first lookahead lets
# the search skip to those characters.
_JUNCTION_AT = re.compile(r"(?=[\"'\\])(?=(" + _JUNCTION + "))")
# The escapes that can produce a printable character: hexadecimal, Unicode,
# named and octal.
_ESCAPE = re.compile(r"\\(x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|N\{[^}\n]*\}|[0-7]{1,3})")
# The characters the single-letter escapes produce (\n, \t, \\, \' and so on).
_SIMPLE_ESCAPED = frozenset("\\'\"\a\b\f\n\r\t\v")


def _escaped_character(escape: str) -> str | None:
    """The character one escape produces, or None when it names none."""
    kind, body = escape[0], escape[1:]
    if kind == "N":
        try:
            return unicodedata.lookup(body[1:-1])
        except KeyError:
            return None
    code = int(body, 16) if kind in "xuU" else int(escape, 8)
    # \UFFFFFFFF is no character. In a string literal it does not compile,
    # but in a comment or a raw string it is plain text, and the file is fine.
    return chr(code) if code <= sys.maxunicode else None


@functools.cache
def _escaped_characters(text: str) -> frozenset[str] | None:
    """The characters the escapes in ``text`` produce; None when one cannot be read."""
    escaped: set[str] = set()
    for match in _ESCAPE.finditer(text):
        produced = _escaped_character(match.group(1))
        if produced is None:
            return None
        escaped.add(produced)
    return frozenset(escaped)


@functools.cache
def _junctions(text: str) -> dict[str, list[int]]:
    """For each character just after a junction in ``text``, where the junctions before it start."""
    junctions: dict[str, list[int]] = {}
    # Every position is tried, so a match at a quote that is not a real
    # junction cannot hide the real one after it.
    for match in _JUNCTION_AT.finditer(text):
        end = match.end(1)
        if end < len(text):
            junctions.setdefault(text[end], []).append(match.start())
    return junctions


def may_hold_string(text: str, needle: str, *, casefold: bool = False) -> bool:
    """Whether a string literal in ``text`` can hold ``needle`` in its value.

    A literal's value is its text, except where an escape sequence produces a
    character or adjacent literals are joined. So when ``needle`` is not in the
    text, a value can hold it only if an escape in the text produces one of its
    characters, or a junction between two literals (or a backslash-newline in
    one) falls inside it, with the part of ``needle`` before the junction just
    before it and the next character of ``needle`` just after it.

    With ``casefold``, whether a value's casefold can hold ``needle``'s. Python
    casefolds a string one character at a time and no character folds into a
    quote, a backslash, whitespace or ``#``, so the same reasoning holds on the
    casefolded text, with the escapes read as written and their characters
    casefolded.
    """
    written = text
    if casefold:
        text, needle = text.casefold(), needle.casefold()
    if not needle or needle in text:
        return True
    if "\\" in written and _SIMPLE_ESCAPED.intersection(needle):
        return True
    if _JUNCTION_CHARACTERS.intersection(needle):
        return True
    escaped = _escaped_characters(written)
    if escaped is None:
        return True
    if casefold:
        escaped = frozenset("".join(character.casefold() for character in escaped))
    if escaped.intersection(needle):
        return True
    junctions = _junctions(text)
    return any(
        text.endswith(needle[:index], 0, start)
        for index in range(1, len(needle))
        for start in junctions.get(needle[index], ())
    )


@functools.cache
def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def may_name(text: str, identifier: str) -> bool:
    """Whether ``text`` can hold ``identifier`` as a name, attribute or imported name.

    An identifier is one token, written as it is, except that Python
    normalises non-ASCII identifiers to NFKC (a fullwidth letter is read as
    its ASCII letter), so a file that is not ASCII is also searched normalised.
    """
    if identifier in text:
        return True
    return not text.isascii() and identifier in _normalized(text)


@functools.cache
def source_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@functools.cache
def source_tree(path: Path) -> ast.Module:
    """The parsed tree of ``path``, shared by every scan in this process; do not change it."""
    return ast.parse(source_text(path))

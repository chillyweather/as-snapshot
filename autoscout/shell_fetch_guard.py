"""Stop an agent's shell command that would fetch a Host Policy host with a network program (#1396).

The Web Door (``autoscout/web_door.py``) covers the requests AutoScout's own
code sends. An agent's own ``curl`` from a terminal is outside it, and both
recorded incidents were of that kind (Aladin on 2026-11-29, twelve Amazon
requests on 2026-12-04). This module is the decision behind the project hook
of agent sessions (``.claude/settings.json``, ``.codex/hooks.json``): given the
text of a shell command, it finds every invocation of a network program
(:data:`NETWORK_PROGRAMS`) in command position, reads the hosts from that
invocation's arguments, and looks each one up in the Host Policy with the
loader the door uses. A host with an entry stops the command: a refused one
with the entry's basis, an allowed one with the door-backed command to run
instead (``./scripts/read-page``, or ``./scripts/probe-source`` for a
candidate source). A host without an entry, and a command that only mentions
a host in text (an ``echo``, a ``grep`` pattern, a commit message, a heredoc
body), are not stopped.

It is a guard for a well-meaning agent, not a security boundary: a script
that calls a network program itself, a Python one-liner with ``urllib``, or a
URL from a value the command line does not show passes it. See
``docs/operator/web-door.md``.

``python -m autoscout.shell_fetch_guard`` is the hook: it reads the tool call
the agent harness sends on stdin (``tool_name`` and ``tool_input.command``,
the shape Claude Code and Codex share) and exits 2 with the message on
stderr to stop it, 0 to let it run.
"""

from __future__ import annotations

import itertools
import json
import re
import sys
from collections.abc import Iterator
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field

from autoscout.host_policy import HostPolicy
from autoscout.host_policy import HostPolicyEntry
from autoscout.host_policy import HostPolicyError
from autoscout.host_policy import committed_policy
from autoscout.host_policy import url_host

# The programs that fetch a URL named on their command line: curl, GNU Wget (and Wget2), HTTPie (``http``,
# ``https``) and its Rust twin xh, aria2, and the text browsers. The gate's stake keeps its own, wider list
# (it also forbids ssh, scp and rsync in package code); this one is what an agent reaches for to read a page.
NETWORK_PROGRAMS = frozenset(
    {"curl", "wget", "wget2", "http", "https", "xh", "xhs", "aria2c", "lynx", "w3m", "links", "elinks"}
)

# The command that reads one page through the Web Door, and the probe for a candidate source.
READ_PAGE_COMMAND = "./scripts/read-page"
PROBE_COMMAND = "./scripts/probe-source --url"

# The hook's exit codes: Claude Code and Codex both read 2, with the reason on stderr, as "do not run it".
ALLOW_EXIT_CODE = 0
STOP_EXIT_CODE = 2

_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
# Words that start a compound command or negate one; what follows is a command.
_LEADING_KEYWORDS = frozenset({"!", "{", "}", "if", "then", "else", "elif", "do", "while", "until"})
# Words whose arguments are not a command (a loop's list, a case's word, a function's name).
_NOT_A_COMMAND = frozenset({"for", "case", "select", "function", "fi", "done", "esac", "in"})
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")


# ── Reading shell text ────────────────────────────────────────────────────


# An expansion ($name, ${…}, $(…), `…`) is kept in a word between these two characters, so a later step can
# tell it from the same text in single quotes, which the shell leaves alone.
_OPEN = "\x01"
_CLOSE = "\x02"
_EXPANSION = re.compile("\x01([^\x01\x02]*)\x02")
_PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!-]")
# Substitutions and subshells nested deeper than this are not read; the command is then read as text.
_MAX_DEPTH = 100


def _expansion(text: str) -> str:
    return f"{_OPEN}{text}{_CLOSE}"


def shown(word: str) -> str:
    """*word* as the agent wrote it: each expansion marker back as ``$name``, ``${…}``, ``$(…)`` or a backtick."""

    def one(match: re.Match[str]) -> str:
        text = match.group(1)
        return text if text.startswith("`") else "$" + text

    return _EXPANSION.sub(one, word)


# What a redirection operator is, when it is not a heredoc.
_TARGET = "target"
_PROCESS_SUBSTITUTION = "process-substitution"


class Unparseable(ValueError):
    """The text is not shell this reader can split: an unbalanced quote, substitution or parameter expansion."""


@dataclass
class _Command:
    """One simple command: its words (redirections dropped) and the bodies of its heredocs."""

    words: list[str] = field(default_factory=list)
    heredocs: list[str] = field(default_factory=list)


@dataclass
class _Heredoc:
    command: _Command
    delimiter: str
    strip_tabs: bool


class _Reader:
    """Splits shell text into simple commands, the ones in substitutions and subshells included.

    It reads what bash would run, not what bash would print: quotes, escapes,
    ``$(…)``, backticks, ``<(…)``, subshells, the list and pipe operators,
    redirections (their targets are not arguments), comments and heredocs (a
    heredoc's body is data). Expansions keep their text. It is not a shell:
    it does not expand variables, aliases or globs.
    """

    def __init__(self, text: str, depth: int = 0, *, elements_only: bool = False) -> None:
        if depth > _MAX_DEPTH:
            raise Unparseable("substitutions are nested too deep")
        self.text = text
        self.pos = 0
        self.depth = depth
        self.commands: list[_Command] = []
        # An array's elements (``NAME=(…)``): its own words are values, not commands; only its substitutions run.
        self._elements_depth = depth if elements_only else -1

    def read(self) -> list[_Command]:
        self._sequence(closing=None)
        return self.commands

    def _nested(self, closing: str) -> None:
        """Read a subshell or a substitution up to *closing*, one level deeper."""
        self.depth += 1
        if self.depth > _MAX_DEPTH:
            raise Unparseable("substitutions are nested too deep")
        self._sequence(closing=closing)
        self.depth -= 1

    def _sequence(self, closing: str | None) -> None:
        """Read commands until *closing* (``)``) or the end; nested reads add their commands too.

        It keeps the command being read, its current word, whether the next
        word is a redirection's target (dropped), and the heredocs whose
        bodies start after the line ends.
        """
        command = _Command()
        word: list[str] = []
        started = False
        skip_next = False
        pending: list[_Heredoc] = []
        text = self.text

        def end_word() -> None:
            nonlocal word, started, skip_next
            if started:
                if skip_next:
                    skip_next = False
                else:
                    command.words.append("".join(word))
            word, started = [], False

        def end_command() -> None:
            nonlocal command
            end_word()
            if (command.words or command.heredocs) and self.depth != self._elements_depth:
                self.commands.append(command)
            command = _Command()

        while self.pos < len(text):
            char = text[self.pos]
            if closing is not None and char == closing:
                self.pos += 1
                end_command()
                return
            if char in " \t":
                end_word()
                self.pos += 1
            elif char == "\n":
                end_command()
                self.pos += 1
                self._heredoc_bodies(pending)
                pending = []
            elif char == "#" and not started:
                newline = text.find("\n", self.pos)
                self.pos = len(text) if newline < 0 else newline
            elif char == "\\":
                if text.startswith("\\\n", self.pos):
                    self.pos += 2
                else:
                    word.append(text[self.pos + 1 : self.pos + 2])
                    started = True
                    self.pos += 2
            elif char == "'":
                word.append(self._single_quoted())
                started = True
            elif char == '"':
                word.append(self._double_quoted())
                started = True
            elif char == "`":
                word.append(self._backticks())
                started = True
            elif char == "$":
                word.append(self._dollar())
                started = True
            elif char == "(":
                if started and "".join(word).endswith("="):
                    # An array assignment: NAME=(a b c). Its words are values; a substitution among them runs.
                    elements = self._balanced("(", ")")
                    self.commands.extend(_Reader(elements[1:-1], self.depth + 1, elements_only=True).read())
                    word.append(elements)
                    continue
                end_command()
                self.pos += 1
                self._nested(closing=")")
            elif char == ")":
                # A stray closing bracket: a case pattern, or bad shell; it ends the command either way.
                end_command()
                self.pos += 1
            elif char in ";&|":
                if char == "&" and text.startswith("&>", self.pos):
                    end_word()
                    self.pos += 3 if text.startswith("&>>", self.pos) else 2
                    skip_next = True
                    continue
                end_command()
                self.pos += 1
            elif char in "<>":
                if started and "".join(word).isdigit():
                    word, started = [], False  # a file descriptor number: 2>file
                else:
                    end_word()
                redirection = self._redirection()
                if isinstance(redirection, tuple):
                    pending.append(_Heredoc(command, *redirection))
                elif redirection == _PROCESS_SUBSTITUTION:
                    word.append("<(…)")
                    started = True
                else:
                    skip_next = True
            else:
                word.append(char)
                started = True
                self.pos += 1
        if closing is not None:
            raise Unparseable(f"no closing {closing!r}")
        end_command()

    def _single_quoted(self) -> str:
        end = self.text.find("'", self.pos + 1)
        if end < 0:
            raise Unparseable("a single quote is not closed")
        value = self.text[self.pos + 1 : end]
        self.pos = end + 1
        return value

    def _double_quoted(self) -> str:
        self.pos += 1
        value: list[str] = []
        text = self.text
        while self.pos < len(text):
            char = text[self.pos]
            if char == '"':
                self.pos += 1
                return "".join(value)
            if char == "\\":
                value.append(text[self.pos + 1 : self.pos + 2])
                self.pos += 2
            elif char == "`":
                value.append(self._backticks())
            elif char == "$":
                value.append(self._dollar())
            else:
                value.append(char)
                self.pos += 1
        raise Unparseable("a double quote is not closed")

    def _backticks(self) -> str:
        """A backtick substitution: its commands run, so they are read; its word keeps an expansion marker."""
        text = self.text
        index = self.pos + 1
        inner: list[str] = []
        while index < len(text) and text[index] != "`":
            if text[index] == "\\" and index + 1 < len(text):
                inner.append(text[index + 1])
                index += 2
            else:
                inner.append(text[index])
                index += 1
        if index >= len(text):
            raise Unparseable("a backtick substitution is not closed")
        self.pos = index + 1
        self.commands.extend(_Reader("".join(inner), self.depth + 1).read())
        return _expansion("`…`")

    def _dollar(self) -> str:
        """An expansion at ``pos``, as an expansion marker around its text; ``$'…'`` is a quote, not an expansion."""
        text = self.text
        if text.startswith("$((", self.pos):
            self.pos += 1
            return _expansion(self._balanced("(", ")"))
        if text.startswith("$(", self.pos):
            self.pos += 2
            self._nested(closing=")")
            return _expansion("(…)")
        if text.startswith("${", self.pos):
            self.pos += 1
            return _expansion(self._balanced("{", "}"))
        if text.startswith("$'", self.pos):
            return self._ansi_c_quoted()
        name = _PARAMETER.match(text, self.pos + 1)
        if name is None:
            self.pos += 1
            return "$"
        self.pos = name.end()
        return _expansion(name.group(0))

    def _ansi_c_quoted(self) -> str:
        text = self.text
        index = self.pos + 2
        value: list[str] = []
        while index < len(text) and text[index] != "'":
            if text[index] == "\\" and index + 1 < len(text):
                value.append(text[index : index + 2])
                index += 2
            else:
                value.append(text[index])
                index += 1
        if index >= len(text):
            raise Unparseable("a $'…' quote is not closed")
        self.pos = index + 1
        return "".join(value)

    def _balanced(self, opening: str, closing: str) -> str:
        """The text from the opening bracket at ``pos`` to its match, quotes respected; it is kept as text."""
        text = self.text
        depth, index, quote = 0, self.pos, ""
        while index < len(text):
            char = text[index]
            if quote:
                if char == "\\" and quote == '"':
                    index += 1
                elif char == quote:
                    quote = ""
            elif char in "'\"":
                quote = char
            elif char == opening:
                depth += 1
            elif char == closing:
                depth -= 1
                if depth == 0:
                    value = text[self.pos : index + 1]
                    self.pos = index + 1
                    return value
            index += 1
        raise Unparseable(f"a {opening!r} is not closed")

    def _redirection(self) -> tuple[str, bool] | str:
        """Read a redirection operator at ``pos``: a heredoc's delimiter and tab rule, or what the operator is.

        A process substitution's commands are read, and it is a word itself
        (:data:`_PROCESS_SUBSTITUTION`). Any other operator takes the next
        word as its target (:data:`_TARGET`): a file name, a descriptor, a
        here-string; the caller drops it.
        """
        text = self.text
        if text.startswith(("<(", ">("), self.pos):
            self.pos += 2
            self._nested(closing=")")
            return _PROCESS_SUBSTITUTION
        if text.startswith("<<<", self.pos):
            self.pos += 3
            return _TARGET
        if text.startswith("<<", self.pos):
            self.pos += 2
            strip_tabs = text.startswith("-", self.pos)
            if strip_tabs:
                self.pos += 1
            return self._heredoc_delimiter(), strip_tabs
        for operator in (">>", ">|", ">&", "<&", "<>", ">", "<"):
            if text.startswith(operator, self.pos):
                self.pos += len(operator)
                return _TARGET
        raise AssertionError("not a redirection")  # pragma: no cover - the caller saw < or >

    def _heredoc_delimiter(self) -> str:
        text = self.text
        while self.pos < len(text) and text[self.pos] in " \t":
            self.pos += 1
        delimiter: list[str] = []
        while self.pos < len(text) and text[self.pos] not in " \t\n;&|<>()":
            char = text[self.pos]
            if char in "'\"":
                end = text.find(char, self.pos + 1)
                if end < 0:
                    raise Unparseable("a heredoc delimiter's quote is not closed")
                delimiter.append(text[self.pos + 1 : end])
                self.pos = end + 1
            elif char == "\\":
                delimiter.append(text[self.pos + 1 : self.pos + 2])
                self.pos += 2
            else:
                delimiter.append(char)
                self.pos += 1
        if not delimiter:
            raise Unparseable("a heredoc has no delimiter")
        return "".join(delimiter)

    def _heredoc_bodies(self, pending: list[_Heredoc]) -> None:
        """Read each pending heredoc's body, line by line up to its delimiter (or the end), into its command."""
        text = self.text
        for heredoc in pending:
            lines: list[str] = []
            while self.pos < len(text):
                newline = text.find("\n", self.pos)
                end = len(text) if newline < 0 else newline
                line = text[self.pos : end]
                self.pos = end + 1 if newline >= 0 else end
                if (line.lstrip("\t") if heredoc.strip_tabs else line) == heredoc.delimiter:
                    break
                lines.append(line)
            heredoc.command.heredocs.append("\n".join(lines))
            if not any(command is heredoc.command for command in self.commands):
                self.commands.append(heredoc.command)


def simple_commands(text: str) -> list[_Command]:
    """Every simple command bash would run for *text*; raises :class:`Unparseable`."""
    return _Reader(text).read()


# ── Finding network programs in command position ──────────────────────────


@dataclass(frozen=True)
class Invocation:
    """A network program in command position, its arguments, and the values the line gives its variables."""

    program: str
    arguments: tuple[str, ...]
    env: Mapping[str, Sequence[str]] = field(default_factory=dict, compare=False)


def _program_name(word: str) -> str:
    """``/usr/bin/curl`` and ``curl`` are both ``curl``; a quoted or escaped name too (the reader removed those)."""
    return word.rsplit("/", 1)[-1]


# Wrappers that run the command after their own options: the options that take a value, by wrapper.
_WRAPPER_VALUED_OPTIONS: dict[str, frozenset[str]] = {
    "sudo": frozenset({"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group", "--chdir"}),
    "doas": frozenset({"-u", "-C"}),
    "env": frozenset({"-u", "-C", "--unset", "--chdir", "-S", "--split-string"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "-n", "-t", "--class", "--classdata"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}),
    "xargs": frozenset(
        {
            "-a",
            "-d",
            "-E",
            "-I",
            "-L",
            "-n",
            "-P",
            "-s",
            "--arg-file",
            "--delimiter",
            "--eof",
            "--replace",
            "--max-lines",
            "--max-args",
            "--max-procs",
            "--max-chars",
            "--process-slot-var",
        }
    ),  # fmt: skip
    "watch": frozenset({"-n", "--interval"}),
    "time": frozenset({"-f", "-o", "--format", "--output"}),
    "nohup": frozenset(),
    "command": frozenset(),
    "builtin": frozenset(),
    "chronic": frozenset(),
    "unbuffer": frozenset(),
}
# Wrappers that take one positional argument before the command: timeout's duration.
_WRAPPER_POSITIONALS = {"timeout": 1}


def _after_options(words: Sequence[str], valued: frozenset[str]) -> int:
    """The index of the first word after a wrapper's options (``--`` is skipped as one)."""
    index = 0
    while index < len(words):
        word = words[index]
        if not word.startswith("-") or word == "-":
            return index
        # -n 10 takes the next word; -n10, -oL and --adjustment=10 carry their value.
        index += 2 if word in valued else 1
    return index


# ``uv run``'s options that take a value; GNU parallel's.
_UV_RUN_VALUED = frozenset(
    {
        "--with", "--with-editable", "--with-requirements", "--python", "-p", "--project", "--directory",
        "--env-file", "--extra", "--group", "--package", "--index", "--index-url", "--extra-index-url",
    }
)  # fmt: skip
_PARALLEL_VALUED = frozenset(
    {
        "-j", "-P", "--jobs", "-a", "--arg-file", "-S", "--sshlogin", "--delay", "--timeout", "-n", "--max-args",
        "-N", "-I", "--colsep", "-C", "-d", "--delimiter", "-E", "--results", "--joblog", "--tagstring",
    }
)  # fmt: skip


def invocations(
    words: Sequence[str], heredocs: Sequence[str] = (), env: Mapping[str, Sequence[str]] | None = None
) -> Iterator[Invocation]:
    """The network-program invocations one simple command makes, through wrappers and ``sh -c`` scripts.

    *env* holds the values the command line gives each variable (:func:`variables`); a script read from
    ``sh -c`` or ``eval`` adds its own.
    """
    env = {} if env is None else env
    words = list(words)
    while words:
        while words and (_ASSIGNMENT.match(words[0]) or words[0] in _LEADING_KEYWORDS):
            words = words[1:]
        if words and words[0] == "function":
            words = words[2:]  # function NAME { …: the body is a command
            continue
        if not words or words[0] in _NOT_A_COMMAND:
            return
        program = _program_name(words[0])
        rest = words[1:]
        if program in _WRAPPER_VALUED_OPTIONS:
            start = _after_options(rest, _WRAPPER_VALUED_OPTIONS[program])
            start += _WRAPPER_POSITIONALS.get(program, 0)
            words = rest[start:]
            continue
        if program == "uv" and rest[:1] == ["run"]:
            words = rest[1 + _after_options(rest[1:], _UV_RUN_VALUED) :]
            continue
        if program == "parallel":
            words = _parallel_command(rest)
            continue
        if program in _SHELLS:
            yield from _shell_invocations(rest, heredocs, env)
            return
        if program == "eval":
            yield from _script_invocations(" ".join(rest), env)
            return
        if program in NETWORK_PROGRAMS:
            yield Invocation(program, tuple(rest), env)
        return


def _parallel_command(arguments: Sequence[str]) -> list[str]:
    """``parallel [options] COMMAND ARGS ::: VALUES``: the command, with each value of ``:::`` as an argument."""
    words = list(arguments[_after_options(arguments, _PARALLEL_VALUED) :])
    if ":::" not in words:
        return words[: words.index("::::")] if "::::" in words else words  # values read from a file
    split = words.index(":::")
    values = [word for word in words[split + 1 :] if word not in (":::", "::::")]
    return words[:split] + values


def _shell_invocations(
    arguments: Sequence[str], heredocs: Sequence[str], env: Mapping[str, Sequence[str]]
) -> Iterator[Invocation]:
    """``bash -c SCRIPT`` reads SCRIPT; ``bash`` fed a heredoc reads the heredoc; ``bash file`` is not read."""
    index = 0
    while index < len(arguments):
        word = arguments[index]
        if word in ("-o", "-O", "--rcfile", "--init-file"):
            index += 2
            continue
        if word.startswith("-") and not word.startswith("--") and "c" in word[1:]:
            if index + 1 < len(arguments):
                yield from _script_invocations(arguments[index + 1], env)
            return
        if not word.startswith("-") and not word.startswith("+"):
            return  # a script file: its commands are not on this line
        index += 1
    for body in heredocs:
        yield from _script_invocations(body, env)


def _script_invocations(script: str, env: Mapping[str, Sequence[str]]) -> Iterator[Invocation]:
    """The invocations of a script given as text, with its own variables added to *env*.

    A script this reader cannot split makes the whole command unreadable (:class:`Unparseable`).
    """
    commands = simple_commands(script)
    inner = _merged(env, variables(commands))
    for command in commands:
        yield from invocations(command.words, command.heredocs, inner)


# ── The values a command line gives its variables ───────────────────────────

_DECLARATIONS = frozenset({"export", "local", "declare", "readonly", "typeset"})
# The caps on reading values. A target stands for at most _MAX_CANDIDATES texts, a command for at most
# _MAX_CHECKS in all, and a word holds at most _MAX_EXPANSIONS expansions and brace groups. Past a cap the
# texts are not made one by one (their number grows as a product): the command is read as text instead, as an
# unreadable one is, and stopped when it names a network program and a host with an entry.
_MAX_CANDIDATES = 64
_MAX_CHECKS = 1024
_MAX_EXPANSIONS = 32
# A variable read inside one of its own values is followed this many times.
_MAX_VALUE_DEPTH = 3


class TooManyValues(Exception):
    """A target stands for more texts than the guard reads one by one."""


def variables(commands: Sequence[_Command]) -> dict[str, list[str]]:
    """Each variable's values the command line shows: ``for NAME in WORDS`` and ``NAME=value`` (arrays too).

    It does not follow the order the shell runs them in: every value a
    variable is given anywhere in the command counts. A value the line does
    not show (``u=$(cat f)``, ``read u``) is kept as the expansion it is, so it
    resolves to no host.
    """
    found: dict[str, list[str]] = {}
    for command in commands:
        words = _past_keywords(command.words)
        if len(words) >= 3 and words[0] == "for" and words[2] == "in":
            found.setdefault(words[1], []).extend(words[3:])
            continue
        if words and words[0] in _DECLARATIONS:
            words = [word for word in words[1:] if not word.startswith("-")]
        for word in words:
            match = _ASSIGNMENT.match(word)
            if match is None:
                break
            name = match.group(0).rstrip("+=")
            found.setdefault(name, []).extend(_assigned_values(word[match.end() :]))
    return found


def _past_keywords(words: Sequence[str]) -> list[str]:
    """*words* past the keywords that open a compound command (``do``, ``then``, ``{``, ``time``, ``function f``).

    ``do U=…; curl "$U"`` on one line is one simple command to the reader, ``do`` first.
    """
    words = list(words)
    while words:
        if words[0] in _LEADING_KEYWORDS:
            words = words[1:]
        elif words[0] == "time":
            words = words[1 + _after_options(words[1:], _WRAPPER_VALUED_OPTIONS["time"]) :]
        elif words[0] == "function":
            words = words[2:]
        else:
            break
    return words


def _assigned_values(value: str) -> list[str]:
    """The values of one assignment: an array's elements for ``(a b c)``, else the value."""
    if value.startswith("(") and value.endswith(")"):
        try:
            return [word for command in simple_commands(value[1:-1]) for word in command.words]
        except Unparseable:
            return []
    return [value]


def _merged(env: Mapping[str, Sequence[str]], more: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    merged = {name: list(values) for name, values in env.items()}
    for name, values in more.items():
        merged.setdefault(name, []).extend(values)
    return merged


_NAMED = re.compile(r"\{?#?([A-Za-z_][A-Za-z0-9_]*)(\[[^]]*\])?(\}?)$")


def _expansion_name(text: str) -> str | None:
    """The variable an expansion's text reads whole (``u``, ``{u}``, ``{u[@]}``), or ``None`` (a transform, ``$(…)``)."""
    match = _NAMED.match(text)
    if match is None or text.startswith("{#") or (text.startswith("{") != bool(match.group(3))):
        return None
    if match.group(2) is not None and not text.startswith("{"):
        return None
    return match.group(1)


def candidates(word: str, env: Mapping[str, Sequence[str]]) -> list[str]:
    """The texts *word* can stand for: braces expanded, and each variable it reads whole given its shown values.

    An expansion the line gives no value for is kept as it is (a marker). A
    value with whitespace also stands for each of its words, as the shell
    splits an unquoted ``$TLDS``. Raises :class:`TooManyValues` past
    :data:`_MAX_CANDIDATES` texts, before making more.
    """
    found = list(itertools.islice(_texts(word, env, 0), _MAX_CANDIDATES + 1))
    if len(found) > _MAX_CANDIDATES:
        raise TooManyValues(word)
    return found


def _texts(word: str, env: Mapping[str, Sequence[str]], depth: int) -> Iterator[str]:
    """The texts *word* stands for, one at a time: each is made only when it is asked for."""
    matches = list(itertools.islice(_EXPANSION.finditer(word), _MAX_EXPANSIONS + 1))
    if len(matches) > _MAX_EXPANSIONS:
        raise TooManyValues(word)

    def walk(index: int, start: int, done: str) -> Iterator[str]:
        if index == len(matches):
            yield from _brace_words(done + word[start:], 0)
            return
        match = matches[index]
        literal = done + word[start : match.start()]
        name = _expansion_name(match.group(1))
        known = env.get(name, ()) if name is not None and depth < _MAX_VALUE_DEPTH else ()
        if not known:
            yield from walk(index + 1, match.end(), literal + match.group(0))
            return
        for value in known:
            for part in [value, *value.split()] if len(value.split()) > 1 else [value]:
                for option in _texts(part, env, depth + 1):
                    yield from walk(index + 1, match.end(), literal + option)

    yield from walk(0, 0, "")


_BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")


def _brace_words(word: str, groups: int) -> Iterator[str]:
    """*word* with its brace alternatives expanded, as bash expands ``www.amazon.{com,de}``; one at a time."""
    match = _BRACES.search(word)
    if match is None or _OPEN in match.group(0):
        yield word
        return
    if groups >= _MAX_EXPANSIONS:
        raise TooManyValues(word)
    head, tail = word[: match.start()], word[match.end() :]
    for option in match.group(1).split(","):
        yield from _brace_words(f"{head}{option}{tail}", groups + 1)


# ── Reading the targets of an invocation ───────────────────────────────────

# The options of each network program that take a value in the next word, so the value is not read as a
# target ("-o page.html", "-H 'Host: x'"). An option not listed is taken as a flag; ``--name=value`` is
# one word. curl's ``--url`` is a target; ``--resolve`` and ``--connect-to`` are values like any other.
_CURL_SHORT_VALUED = frozenset("AbcCdDeEFHKmoPQrtTuUwxXyYz")
_CURL_LONG_VALUED = frozenset(
    {
        "--abstract-unix-socket", "--alt-svc", "--aws-sigv4", "--cacert", "--capath", "--cert", "--cert-type",
        "--ciphers", "--config", "--connect-timeout", "--connect-to", "--continue-at", "--cookie", "--cookie-jar",
        "--create-file-mode", "--data", "--data-ascii", "--data-binary", "--data-raw", "--data-urlencode",
        "--dns-interface", "--dns-ipv4-addr", "--dns-ipv6-addr", "--dns-servers", "--dump-header", "--etag-compare",
        "--etag-save", "--expect100-timeout", "--form", "--form-string", "--ftp-port", "--happy-eyeballs-timeout-ms",
        "--header", "--hostpubmd5", "--interface", "--json", "--keepalive-time", "--key", "--key-type",
        "--limit-rate", "--local-port", "--max-filesize", "--max-redirs", "--max-time", "--netrc-file", "--noproxy",
        "--oauth2-bearer", "--output", "--output-dir", "--pass", "--pinnedpubkey", "--preproxy", "--proto",
        "--proto-default", "--proto-redir", "--proxy", "--proxy-header", "--proxy-user", "--quote", "--random-file",
        "--range", "--rate", "--referer", "--request", "--request-target", "--resolve", "--retry", "--retry-delay",
        "--retry-max-time", "--speed-limit", "--speed-time", "--stderr", "--telnet-option", "--time-cond",
        "--trace", "--trace-ascii", "--unix-socket", "--upload-file", "--user", "--user-agent", "--variable",
        "--write-out",
    }
)  # fmt: skip
_WGET_SHORT_VALUED = frozenset("aABDeiIlOoPQRtTUwX")
_WGET_LONG_VALUED = frozenset(
    {
        "--accept", "--append-output", "--base", "--bind-address", "--body-data", "--body-file", "--ca-certificate",
        "--certificate", "--config", "--connect-timeout", "--directory-prefix", "--dns-timeout", "--domains",
        "--exclude-directories", "--execute", "--header", "--http-password", "--http-user", "--include-directories",
        "--input-file", "--level", "--limit-rate", "--load-cookies", "--method", "--output-document",
        "--output-file", "--password", "--post-data", "--post-file", "--private-key", "--quota", "--read-timeout",
        "--referer", "--reject", "--save-cookies", "--timeout", "--tries", "--user", "--user-agent", "--wait",
        "--waitretry",
    }
)  # fmt: skip
_HTTPIE_SHORT_VALUED = frozenset("aAops")
_HTTPIE_LONG_VALUED = frozenset(
    {
        "--auth", "--auth-type", "--cert", "--cert-key", "--format-options", "--max-redirects", "--output",
        "--pretty", "--print", "--proxy", "--session", "--session-read-only", "--style", "--timeout", "--verify",
    }
)  # fmt: skip
_ARIA2_SHORT_VALUED = frozenset("dijklostxU")
_NO_VALUED: frozenset[str] = frozenset()

_VALUED_OPTIONS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "curl": (_CURL_SHORT_VALUED, _CURL_LONG_VALUED),
    "wget": (_WGET_SHORT_VALUED, _WGET_LONG_VALUED),
    "wget2": (_WGET_SHORT_VALUED, _WGET_LONG_VALUED),
    "http": (_HTTPIE_SHORT_VALUED, _HTTPIE_LONG_VALUED),
    "https": (_HTTPIE_SHORT_VALUED, _HTTPIE_LONG_VALUED),
    "xh": (_HTTPIE_SHORT_VALUED, _HTTPIE_LONG_VALUED),
    "xhs": (_HTTPIE_SHORT_VALUED, _HTTPIE_LONG_VALUED),
    "aria2c": (_ARIA2_SHORT_VALUED, _NO_VALUED),
}
# HTTPie and xh take one URL, after an optional method, and then request items (headers, fields).
_ONE_URL_PROGRAMS = frozenset({"http", "https", "xh", "xhs"})
_HTTP_METHOD = re.compile(r"[A-Za-z]+")


def targets(invocation: Invocation) -> list[str]:
    """The URLs and bare hosts an invocation is asked to fetch, as written."""
    short_valued, long_valued = _VALUED_OPTIONS.get(invocation.program, (_NO_VALUED, _NO_VALUED))
    found: list[str] = []
    arguments = invocation.arguments
    index = 0
    options_done = False
    while index < len(arguments):
        word = arguments[index]
        index += 1
        if options_done or not word.startswith("-") or word == "-":
            found.append(word)
            continue
        if word == "--":
            options_done = True
        elif word.startswith("--"):
            name, equals, value = word.partition("=")
            if name == "--url":
                if equals:
                    found.append(value)
                elif index < len(arguments):
                    found.append(arguments[index])
                    index += 1
            elif not equals and name in long_valued:
                index += 1
        else:
            # A cluster of short options (-sSL, -o file, -ofile): the first one that takes a value ends it.
            for position, letter in enumerate(word[1:], start=1):
                if letter in short_valued:
                    if position == len(word) - 1:
                        index += 1
                    break
    if invocation.program in _ONE_URL_PROGRAMS:
        if len(found) > 1 and _HTTP_METHOD.fullmatch(found[0]):
            found = found[1:]
        return found[:1]
    return found


# A bare word ending in one of these is a local file (``lynx -dump amazon.html``), not a host.
_FILE_EXTENSIONS = frozenset(
    {
        "html", "htm", "xhtml", "txt", "json", "jsonl", "xml", "pdf", "csv", "tsv", "js", "css", "png", "jpg",
        "jpeg", "gif", "svg", "webp", "gz", "tgz", "tar", "bz2", "xz", "log", "yaml", "yml", "toml", "ini", "cfg",
        "epub", "doc", "docx", "xls", "xlsx", "out", "tmp", "bak",
    }
)  # fmt: skip


def target_host(target: str) -> str:
    """The host a network program connects to for *target*, read as the Web Door reads a URL; ``""`` if none.

    A target with a scheme counts when the scheme is http or https; one
    without is read as curl and wget read it, as ``http://`` plus the target,
    when it has a dot and does not name a file by its extension
    (``amazon.com/dp/…`` is a host, ``amazon.html`` a file, ``GET`` neither).
    A user name before the host (``user@host``), which the door refuses, is
    read past.
    """
    if "://" not in target:
        if "." not in target or _bare_host(target).rsplit(".", 1)[-1].casefold() in _FILE_EXTENSIONS:
            return ""
        target = "http://" + target
    return url_host(target) or url_host(_without_userinfo(target))


def _bare_host(target: str) -> str:
    return re.split(r"[/?#]", target, maxsplit=1)[0]


def _without_userinfo(url: str) -> str:
    scheme, _, rest = url.partition("://")
    authority = _bare_host(rest)
    return f"{scheme}://{authority.rsplit('@', 1)[-1]}{rest[len(authority) :]}"


def template_entries(target: str, policy: HostPolicy) -> tuple[str, tuple[HostPolicyEntry, ...]]:
    """The host as written and the Host Policy entries a target whose host holds an expansion may reach.

    The host's literal labels are looked up with the loader: each whole
    label (``www.amazon.$tld`` has ``amazon``, a label entry) and the literal
    labels after the last expansion (``$sub.npr.org`` ends in ``npr.org``).
    A label that touches an expansion is not whole and is not looked up.
    Every entry with a host or domain under that tail may be reached too
    (``$sub.npr.org`` may be ``apps.npr.org``, another entry).
    """
    masked, originals = _masked(target)
    rest = masked.partition("://")[2] if "://" in masked else masked
    host = _bare_host(rest).rsplit("@", 1)[-1]
    host = re.sub(r":[0-9]*$", "", host).casefold().rstrip(".")
    labels = host.split(".")
    if "://" not in target and labels[-1] in _FILE_EXTENSIONS:
        return "", ()
    whole = [label for label in labels if label and _OPEN not in label and _CLOSE not in label]
    tail: list[str] = []
    for label in reversed(labels):
        if not label or _OPEN in label or _CLOSE in label:
            break
        tail.insert(0, label)
    suffix = ".".join(tail) if len(tail) > 1 else ""
    found: list[HostPolicyEntry] = []
    for name in [*whole, *([suffix] if suffix else [])]:
        entry = policy.entry_for_host(name)
        if entry is not None and entry not in found:
            found.append(entry)
    if found and suffix:
        found.extend(
            entry
            for entry in policy.entries
            if entry not in found
            and any(name == suffix or name.endswith("." + suffix) for name in (*entry.hosts, *entry.domains))
        )
    return shown(_unmasked(host, originals)), tuple(found)


_MASK = re.compile("\x01([0-9]+)\x02")


def _masked(text: str) -> tuple[str, list[str]]:
    """*text* with each expansion's body replaced by its number, so a ``:`` or ``/`` inside one cuts nothing."""
    originals: list[str] = []

    def number(match: re.Match[str]) -> str:
        originals.append(match.group(0))
        return f"{_OPEN}{len(originals) - 1}{_CLOSE}"

    return _EXPANSION.sub(number, text), originals


def _unmasked(text: str, originals: Sequence[str]) -> str:
    return _MASK.sub(lambda match: originals[int(match.group(1))], text)


# ── The verdict ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Stop:
    """One target the command would fetch from a host with a Host Policy entry."""

    program: str
    target: str
    host: str
    entry: HostPolicyEntry
    # A host not written out in full (``$sub.npr.org``): every entry it may be in; empty for a host read whole.
    possible: tuple[HostPolicyEntry, ...] = ()


@dataclass(frozen=True)
class Verdict:
    """What the guard decided: nothing to stop, or each target it stops; ``unparseable`` when the text was not read."""

    stops: tuple[Stop, ...] = ()
    unparseable: bool = False
    too_many: bool = False

    @property
    def stopped(self) -> bool:
        return bool(self.stops)

    def message(self) -> str:
        """The message the agent reads: one paragraph per stopped host, each naming what to run instead."""
        seen: set[tuple[str, str]] = set()
        paragraphs: list[str] = []
        if self.unparseable:
            paragraphs.append(
                "AutoScout could not read this command as shell (an unbalanced quote, bracket or substitution), "
                "and it names a network program together with a host in the Host Policy, so it is stopped. "
                "If the command only mentions the host in text, put that text in a file and pass the file."
            )
        if self.too_many:
            paragraphs.append(
                "This command stands for more URLs than AutoScout reads one by one (a long loop list, many values "
                "or braces), and its text names a network program together with a host in the Host Policy, so it "
                "is stopped. Read the pages of such a host one at a time with "
                f"{READ_PAGE_COMMAND}; if the command only mentions the host in text, put that text in a file."
            )
        for stop in self.stops:
            if (stop.host, stop.entry.id) in seen:
                continue
            seen.add((stop.host, stop.entry.id))
            paragraphs.append(_stop_paragraph(stop))
        return "\n\n".join(paragraphs)


def _stop_paragraph(stop: Stop) -> str:
    if stop.possible:
        return _partial_paragraph(stop)
    entry = stop.entry
    basis = f"Host Policy entry {entry.id!r}: {entry.basis}"
    if entry.refused:
        return (
            f"Stopped: {stop.program} to {stop.host}. This host refuses AutoScout. Do not fetch it in any other way "
            f"(another program, a script, a browser tool).\n{basis}"
        )
    url = stop.target if "://" in stop.target else f"https://{stop.target}"
    if "$" in url or "`" in url:
        url = "<the page's URL>"
    where = (
        " Only the run server reads this entry: run the command on the run server, never on this machine."
        if entry.run_server_only
        else ""
    )
    return (
        f"Stopped: {stop.program} to {stop.host}. A request to this host goes through the Web Door, which keeps "
        f"its Host Policy entry's pause, cap and paths. Read one page with: {READ_PAGE_COMMAND} '{url}'. "
        f"For a candidate source, probe it with: {PROBE_COMMAND} '{url}'.{where}\n{basis}"
    )


def _partial_paragraph(stop: Stop) -> str:
    """A stop on a host the line does not write out in full: which entries it may be in, none asserted."""
    entries = "\n".join(
        f"- {entry.id!r}, "
        f"{'refuses AutoScout' if entry.refused else 'read through the Web Door'}"
        f"{' on the run server only' if entry.run_server_only and not entry.refused else ''}: {entry.basis}"
        for entry in stop.possible
    )
    return (
        f"Stopped: {stop.program} to {stop.host}. The host is not written out in full: part of it is a value this "
        "command line does not give, and the rest is in the Host Policy, so it may be in one of the entries below. "
        f"Write the URL out in full and read one page with: {READ_PAGE_COMMAND} '<the page's URL>'. A host that "
        f"refuses AutoScout is never fetched in any other way.\n{entries}"
    )


def decide(command: str, policy: HostPolicy) -> Verdict:
    """The guard's verdict on the shell *command*, with hosts looked up in *policy*.

    A command that cannot be read as shell is stopped only when its text
    names a network program and a host-like word that has an entry; anything
    else is allowed.
    """
    try:
        commands = simple_commands(command)
        env = variables(commands)
        found = [invocation for simple in commands for invocation in invocations(simple.words, simple.heredocs, env)]
    except Unparseable:
        return _decide_unread(command, policy)
    try:
        return Verdict(_stops(found, policy))
    except TooManyValues:
        return _decide_too_many(command, policy)


def decide_argv(argv: Sequence[str], policy: HostPolicy) -> Verdict:
    """The verdict on a command given as an argument vector (a harness that sends one); not shell text."""
    try:
        found = list(invocations(argv))
    except Unparseable:
        return _decide_unread(" ".join(argv), policy)
    try:
        return Verdict(_stops(found, policy))
    except TooManyValues:
        return _decide_too_many(" ".join(argv), policy)


def _stops(found: Sequence[Invocation], policy: HostPolicy) -> tuple[Stop, ...]:
    """Every stop of the invocations; raises :class:`TooManyValues` past :data:`_MAX_CHECKS` texts in all."""
    stops: list[Stop] = []
    checks = 0
    for invocation in found:
        for target in targets(invocation):
            for candidate in candidates(target, invocation.env):
                checks += 1
                if checks > _MAX_CHECKS:
                    raise TooManyValues(target)
                stops.extend(_candidate_stops(invocation.program, candidate, target, policy))
    return tuple(stops)


def _candidate_stops(program: str, candidate: str, target: str, policy: HostPolicy) -> Iterator[Stop]:
    """The stops for one text a target stands for: a plain URL or host, or one whose host holds an expansion.

    A text made from the line's values that is no host at all (``www.amazon.com de``) is looked up as the
    target written with its expansions, as a value the line does not give would be.
    """
    if _host_holds_expansion(candidate):
        yield from _template_stops(program, candidate, policy)
        return
    plain = _EXPANSION.sub("x", candidate)
    scheme, separator, after = plain.partition("://")
    if separator and _OPEN in candidate.partition("://")[0]:
        plain = "https://" + after  # $scheme://host
    host = target_host(plain)
    if not host and candidate != target and _host_holds_expansion(target):
        yield from _template_stops(program, target, policy)
        return
    entry = policy.entry_for_host(host) if host else None
    if entry is not None:
        yield Stop(program, shown(candidate), host, entry)


def _host_holds_expansion(text: str) -> bool:
    masked = _masked(text)[0]
    rest = masked.partition("://")[2] if "://" in masked else masked
    return _OPEN in _bare_host(rest)


def _template_stops(program: str, target: str, policy: HostPolicy) -> Iterator[Stop]:
    written, possible = template_entries(target, policy)
    if possible:
        yield Stop(program, shown(target), written, possible[0], possible)


_PROGRAM_WORD = re.compile(
    r"(?:^|[\s;&|(`'\"/])(" + "|".join(sorted(map(re.escape, NETWORK_PROGRAMS))) + r")(?=$|[\s;&|)`'\"])"
)
_NOT_HOST_CHARACTERS = re.compile(r"[^A-Za-z0-9_.-]+")


def _decide_unread(command: str, policy: HostPolicy) -> Verdict:
    """A command this reader cannot split: stopped when it names a network program and a host with an entry."""
    stops = _text_stops(command, policy)
    return Verdict(stops, unparseable=bool(stops))


def _decide_too_many(command: str, policy: HostPolicy) -> Verdict:
    """A command past the caps on values: read as text, as an unreadable one is."""
    stops = _text_stops(command, policy)
    return Verdict(stops, too_many=bool(stops))


def _text_stops(command: str, policy: HostPolicy) -> tuple[Stop, ...]:
    """Each host-like word with an entry in *command*, when its text names a network program; one linear pass."""
    program = _PROGRAM_WORD.search(command)
    if program is None:
        return ()
    stops = []
    # One pass over the text: split at every character a host name cannot hold, then look up each dotted word.
    for word in _NOT_HOST_CHARACTERS.split(command):
        word = word.strip(".-")
        if "." not in word:
            continue
        host = url_host("http://" + word)
        entry = policy.entry_for_host(host) if host else None
        if entry is not None:
            stops.append(Stop(program.group(1), word, host, entry))
    return tuple(stops)


# ── The hook ──────────────────────────────────────────────────────────────


def hook(payload: str, policy: HostPolicy) -> tuple[int, str]:
    """The exit code and stderr text for the tool call *payload* (the JSON the harness sends on stdin)."""
    try:
        call = json.loads(payload)
    except ValueError:
        return ALLOW_EXIT_CODE, ""
    if not isinstance(call, dict) or call.get("tool_name") != "Bash":
        return ALLOW_EXIT_CODE, ""
    tool_input = call.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if isinstance(command, str):
        verdict = decide(command, policy)
    elif isinstance(command, list) and all(isinstance(word, str) for word in command):
        verdict = decide_argv(command, policy)
    else:
        return ALLOW_EXIT_CODE, ""
    if verdict.stopped:
        return STOP_EXIT_CODE, verdict.message()
    return ALLOW_EXIT_CODE, ""


def main(stdin: str | None = None) -> int:
    """Read the tool call on stdin; exit 2 with the message on stderr to stop it, 0 to let it run.

    A Host Policy that cannot be loaded does not block the session: the
    command runs, with a warning on stderr (a broken table already fails the
    gate and a weekly run's Stage 0).
    """
    try:
        payload = sys.stdin.buffer.read().decode("utf-8") if stdin is None else stdin
        try:
            policy = committed_policy()
        except HostPolicyError as exc:
            _warn(f"the Host Policy could not be loaded, so nothing is checked: {exc}")
            return ALLOW_EXIT_CODE
        code, message = hook(payload, policy)
    except Exception as exc:  # the hook must never break a session: anything unexpected lets the command run
        _warn(f"the command could not be checked ({type(exc).__name__}: {exc}), so it runs")
        return ALLOW_EXIT_CODE
    if code == STOP_EXIT_CODE:
        print(message, file=sys.stderr)
        return STOP_EXIT_CODE
    return ALLOW_EXIT_CODE


def _warn(text: str) -> None:
    print(f"AutoScout web guard: {text}"[:500], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())

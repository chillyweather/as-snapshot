"""Only the Web Door opens a network connection to a web host (PRD #1386, #1387).

The Web Door (``autoscout/web_door.py``, #1388) looks every request's host up
in the Host Policy (``configs/host-policy.json``), refuses a host that refuses
AutoScout and keeps the host's pause across collectors and processes. That works only
if nothing else opens a connection, so no module under ``autoscout/`` but the
door may, in code:

- use or import a name that opens a connection (``urlopen``,
  ``HTTPSConnection``, ``IMAP4_SSL``, ``create_connection``, ``getaddrinfo``,
  ``socket.socket`` and the others in ``OPENERS``), as a bare name, as an
  attribute (``collectors_pkg().urlopen`` is a use) or in an import;
- import a third-party HTTP library (``requests``, ``httpx``, ``aiohttp``,
  ``urllib3``);
- hold a string constant that names a network program (``curl``, ``wget``,
  ``ssh``, ``scp``, ``rsync``), which is how a subprocess would be told to
  open one.

Docstrings and comments may mention any of them. Request objects, URL
parsing, handler classes, ``ssl`` contexts, ``http.server`` classes and error
types (``HTTPError``, ``URLError``, ``socket.timeout``, ``imaplib.IMAP4.error``)
open nothing and are not findings.

No module but the door uses host pacing (``autoscout/host_pacing.py``), the
door's implementation (#1389): an import of it, in any form, or a use of the
name, pacing a request outside the door, which would skip the Host Policy.

Git is not scanned. Its network subcommands reach ``git`` through helpers:
``git_envelope`` calls ``_git(repo, "push", ...)`` and ``showcase_snapshot``
calls ``_git(["push", ...])``, so neither the constant ``git`` nor the
subcommand sits in one list with the other. A rule precise enough to stay
silent on the unrelated ``"fetch"`` and ``"pull"`` constants elsewhere (a list
literal holding ``"git"`` and a network subcommand) would see only
``showcase_snapshot``'s clone and none of the pushes, so it would claim a
coverage it does not have. Git stays outside the door (#1386, Scope).

The modules that open a connection are listed below, each with the reason
its traffic stays outside the door. Since #1394 every page fetch and public
catalogue lookup goes through the door, so the group of modules "not yet
through the Web Door" is gone, and a module may not be added on that ground.
The list is checked both ways: a module outside it that opens a connection
fails, and so does a module inside it that no longer opens one.

A second, narrower list (``HOLDS_NETWORK_PROGRAM_NAMES``, #1396) names the
modules that hold a network program's name as data, to recognise it. Such a
module is held to the whole rule but for those names, and may import only a
named set of modules (``NAMES_AS_DATA_IMPORTS``), none of which starts a
process or loads a module by name. It is checked both ways too: a module on
it that no longer holds a name fails.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.repo_sources import may_hold_string
from tests.repo_sources import may_name
from tests.repo_sources import source_text
from tests.repo_sources import source_tree

PACKAGE = Path(__file__).resolve().parents[1] / "autoscout"

# The one module that may open a connection without an allowlist entry: the door itself (#1388).
WEB_DOOR = PACKAGE / "web_door.py"
# The door's pacing, which only the door uses (#1389).
HOST_PACING = PACKAGE / "host_pacing.py"
HOST_PACING_NAME = "host_pacing"
HOST_PACING_MODULE = "autoscout.host_pacing"

# The names that open a connection: the standard library's openers for HTTP,
# mail and FTP, and the socket calls below them.
OPENERS = frozenset(
    {
        "urlopen",
        "build_opener",
        "install_opener",
        "urlretrieve",
        "HTTPConnection",
        "HTTPSConnection",
        "IMAP4",
        "IMAP4_SSL",
        "SMTP",
        "SMTP_SSL",
        "FTP",
        "create_connection",
        "getaddrinfo",
    }
)

# ``imaplib.IMAP4.error`` and its kin are exception classes: catching one opens nothing.
IMAP_EXCEPTIONS = frozenset({"error", "abort", "readonly"})

HTTP_LIBRARIES = frozenset({"requests", "httpx", "aiohttp", "urllib3"})

NETWORK_PROGRAMS = frozenset({"curl", "wget", "ssh", "scp", "rsync"})

ALLOWLIST: dict[str, str] = {
    # Traffic that stays outside the door, each for its stated reason; never a web page or a catalogue (#1394).
    # The Codex CLI and the OpenCode CLI are model backends too, but subprocesses; these are the two it connects to.
    "autoscout/model_client.py": "the model backends it connects to itself: the Claude API and OpenCode Go",
    "autoscout/source_collectors/agent_backends.py": (
        "a model call outside the model client, to an OpenAI-compatible chat-completion endpoint; it moves under "
        "the model client with the swappable-provider goal"
    ),
    "autoscout/pw_local_descriptions.py": "model calls for PW-based descriptions: the local model on 127.0.0.1 and DeepSeek's API",
    "autoscout/jev_adapter.py": "TypeSafe Jev's API, the editorial-fit vendor",
    "autoscout/grounded_search_adapter.py": "the search adapter's call to its search vendor, Brave, in its own process",
    "autoscout/housedb_client.py": "Housedb's REST API, Ourhouse's database, GET only, through Ourhouse's WireGuard tunnel",
    "autoscout/pm_mailbox.py": "the AutoScout mailbox (PM and PW mail) over IMAP with SSL, read-only",
    "autoscout/operator_notice.py": "the morning report's mail over SMTP",
    "autoscout/egress_proxy.py": "the filtering proxy that the OpenCode CLI's own traffic goes through",
    "autoscout/night_replay.py": "replaces the socket functions to refuse every connection and name lookup in a night replay",
    "autoscout/taped_replay.py": "replaces the socket functions to refuse connections to other machines in a taped replay",
    "autoscout/web_tape.py": "the Run Tape's web recorder, which chooses the class of every http.client connection, below every opener",
}

# Modules that hold the network programs' names as data, to recognise them, and open nothing and run nothing
# (#1396). A module here is held to the rule above except for those names, and may import only the modules in
# NAMES_AS_DATA_IMPORTS (no relative import, no ``__import__``): with neither ``subprocess``, ``os``,
# ``importlib``, ``asyncio`` nor another AutoScout module that starts one, a name it holds never reaches a
# process. One rule for every route: a process module, a helper that runs a command, a module loaded by name.
HOLDS_NETWORK_PROGRAM_NAMES: dict[str, str] = {
    "autoscout/shell_fetch_guard.py": (
        "the agent hook: it recognises a network program in an agent's shell command and stops one aimed at a "
        "Host Policy host"
    ),
}
# What the guard needs, and nothing that starts a process or loads a module by name.
NAMES_AS_DATA_IMPORTS = frozenset(
    {"__future__", "collections.abc", "dataclasses", "itertools", "json", "re", "sys", "autoscout.host_policy"}
)
# Never on that list: each loads or starts something by a name held as data.
NEVER_IMPORTED_WITH_NAMES = frozenset({"importlib", "asyncio", "subprocess", "os", "pty", "builtins", "runpy"})


def _modules() -> Iterator[Path]:
    for path in sorted(PACKAGE.rglob("*.py")):
        if path != WEB_DOOR:
            yield path


def _relative(path: Path) -> str:
    return path.relative_to(PACKAGE.parent).as_posix()


def _may_open_a_connection(text: str) -> bool:
    """Whether ``text`` can hold a finding; a file that cannot is not parsed (#1341)."""
    return any(may_name(text, name) for name in (*sorted(OPENERS), "socket", *sorted(HTTP_LIBRARIES))) or any(
        may_hold_string(text, program) for program in sorted(NETWORK_PROGRAMS)
    )


def _names_imap(node: ast.expr) -> bool:
    """Whether ``node`` is ``IMAP4`` or ``IMAP4_SSL``, as a name or an attribute (``imaplib.IMAP4``)."""
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None
    return name in {"IMAP4", "IMAP4_SSL"}


def _imported_library(module: str | None) -> str | None:
    root = (module or "").split(".")[0]
    return root if root in HTTP_LIBRARIES else None


def _opens_a_connection(path: Path, *, names_as_data: bool = False) -> list[str]:
    """Every finding in ``path``, as ``line N: name``, in line order.

    One walk over the tree. ``ast.walk`` visits a node before its children,
    so a docstring and the ``IMAP4`` in ``IMAP4.error`` are set aside when
    their parent is visited, before the walk reaches them.

    With *names_as_data* (a module of ``HOLDS_NETWORK_PROGRAM_NAMES``) a
    network program's name is not a finding, and anything that starts a
    process is.
    """
    if names_as_data:
        return sorted(_connection_findings(path, names_as_data=True) + _imports_outside(path), key=_line_order)
    return _connection_findings(path, names_as_data=False)


def _connection_findings(path: Path, *, names_as_data: bool) -> list[str]:
    if not _may_open_a_connection(source_text(path)):
        return []
    set_aside: set[int] = set()
    found: set[tuple[int, str]] = set()
    for node in ast.walk(source_tree(path)):
        if id(node) in set_aside:
            continue
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                set_aside.add(id(first.value))
        elif isinstance(node, ast.Name) and node.id in OPENERS:
            found.add((node.lineno, node.id))
        elif isinstance(node, ast.Attribute):
            if node.attr in OPENERS:
                found.add((node.lineno, node.attr))
            elif node.attr == "socket" and isinstance(node.value, ast.Name) and node.value.id == "socket":
                found.add((node.lineno, "socket.socket"))
            elif node.attr in IMAP_EXCEPTIONS and _names_imap(node.value):
                set_aside.add(id(node.value))
        elif isinstance(node, ast.Import):
            found.update((node.lineno, library) for alias in node.names if (library := _imported_library(alias.name)))
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if library := _imported_library(node.module):
                found.add((node.lineno, library))
            for alias in node.names:
                if alias.name in OPENERS:
                    found.add((node.lineno, alias.name))
                elif node.module == "socket" and alias.name == "socket":
                    found.add((node.lineno, "socket.socket"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in NETWORK_PROGRAMS:
            if not names_as_data:
                found.add((node.lineno, repr(node.value)))
    return [f"line {line}: {name}" for line, name in sorted(found)]


def _line_order(finding: str) -> tuple[int, str]:
    line, _, name = finding.removeprefix("line ").partition(": ")
    return int(line), name


def _imports_outside(path: Path) -> list[str]:
    """Every import in ``path`` outside :data:`NAMES_AS_DATA_IMPORTS`, and every ``__import__``, as ``line N: what``."""
    found: set[tuple[int, str]] = set()
    for node in ast.walk(source_tree(path)):
        if isinstance(node, ast.Import):
            found.update(
                (node.lineno, f"import {alias.name}") for alias in node.names if alias.name not in NAMES_AS_DATA_IMPORTS
            )
        elif isinstance(node, ast.ImportFrom):
            module = f"{'.' * node.level}{node.module or ''}"
            if node.level or module not in NAMES_AS_DATA_IMPORTS:
                found.add((node.lineno, f"from {module} import"))
        elif isinstance(node, ast.Name) and node.id == "__import__":
            found.add((node.lineno, "__import__"))
    return [f"line {line}: {what}" for line, what in sorted(found)]


def test_only_the_web_door_opens_a_network_connection() -> None:
    offenders = {
        _relative(path): found
        for path in _modules()
        if _relative(path) not in ALLOWLIST
        and (found := _opens_a_connection(path, names_as_data=_relative(path) in HOLDS_NETWORK_PROGRAM_NAMES))
    }
    assert not offenders, (
        "These modules open a network connection themselves, which only the Web Door may do. Send the request "
        "through the door (autoscout/web_door.py): one request with web_door.send, a request the caller opens "
        "under its own deadline with web_door.admit and the admission's open, a page run inside web_door.lease. "
        "The door looks the host up in the Host Policy (configs/host-policy.json), refuses a host that refuses "
        "AutoScout, and keeps the host's pause across collectors and processes. A host with terms of its own "
        "gets a Host Policy entry first, with its basis. A module that talks to something other than a web host "
        "is added to ALLOWLIST in this file with its reason.\n"
        + "\n".join(f"  {module}: {', '.join(found)}" for module, found in sorted(offenders.items()))
    )


def test_no_module_is_allowlisted_for_not_being_through_the_door_yet() -> None:
    """Since #1394 every page fetch and catalogue lookup goes through the door: waiting for it is no reason."""
    waiting = [module for module, reason in ALLOWLIST.items() if "not yet" in reason.casefold() or not reason.strip()]
    assert not waiting, (
        "These modules are allowlisted without a reason their traffic stays outside the Web Door. A page fetch "
        "or a catalogue lookup sends through the door (autoscout/web_door.py) instead:\n  " + "\n  ".join(waiting)
    )


def test_every_allowlisted_module_still_opens_a_network_connection() -> None:
    stale = [module for module in ALLOWLIST if not _opens_a_connection(PACKAGE.parent / module)]
    assert not stale, (
        "These allowlisted modules no longer open a network connection. Remove them from ALLOWLIST in "
        "tests/test_web_door_stake.py, so the stake keeps them off the network:\n"
        + "\n".join(f"  {module} ({ALLOWLIST[module]})" for module in stale)
    )


def test_every_module_holding_network_program_names_still_holds_one() -> None:
    stale = [
        module
        for module in HOLDS_NETWORK_PROGRAM_NAMES
        if not any(
            f"'{program}'" in finding
            for finding in _opens_a_connection(PACKAGE.parent / module)
            for program in NETWORK_PROGRAMS
        )
    ]
    assert not stale, (
        "These modules no longer hold a network program's name. Remove them from HOLDS_NETWORK_PROGRAM_NAMES in "
        "tests/test_web_door_stake.py, so the stake holds them to the whole rule again:\n"
        + "\n".join(f"  {module} ({HOLDS_NETWORK_PROGRAM_NAMES[module]})" for module in stale)
    )


def test_no_module_is_on_both_lists() -> None:
    assert not set(ALLOWLIST) & set(HOLDS_NETWORK_PROGRAM_NAMES)


def test_a_module_holding_network_program_names_may_not_open_or_run_anything(tmp_path: Path) -> None:
    module = tmp_path / "guard.py"
    module.write_text(
        "import os\n"
        "import subprocess\n"
        "from urllib.request import urlopen\n"
        "import httpx\n"
        "import importlib\n"
        "import asyncio\n"
        "from autoscout.housedb_tunnel import run_command\n"
        "from . import helpers\n"
        "PROGRAMS = frozenset({'curl', 'wget'})\n"
        "def stop(program):\n"
        "    return program in PROGRAMS or program == 'ssh'\n"
        "async def fetch(url):\n"
        "    subprocess.run(['curl', url], check=False)\n"
        "    os.system('wget ' + url)\n"
        "    importlib.import_module('subprocess').run(['curl', url])\n"
        "    run_command(['curl', url], 20.0)\n"
        "    await asyncio.get_running_loop().subprocess_exec(object, 'curl', url)\n"
        "    __import__('subprocess').run(['curl', url])\n"
        "    return urlopen(url)\n",
        encoding="utf-8",
    )

    assert _opens_a_connection(module, names_as_data=True) == [
        "line 1: import os",
        "line 2: import subprocess",
        "line 3: from urllib.request import",
        "line 3: urlopen",
        "line 4: httpx",
        "line 4: import httpx",
        "line 5: import importlib",
        "line 6: import asyncio",
        "line 7: from autoscout.housedb_tunnel import",
        "line 8: from . import",
        "line 18: __import__",
        "line 19: urlopen",
    ]


@pytest.mark.parametrize(
    "route",
    [
        "import importlib\ndef f(url):\n    importlib.import_module('subprocess').run(['curl', url])\n",
        "from autoscout.housedb_tunnel import run_command\ndef f(url):\n    run_command(['curl', url], 20.0)\n",
        "import asyncio\nasync def f(url):\n    await asyncio.get_running_loop().subprocess_exec(object, 'curl', url)\n",
    ],
    ids=["importlib", "a-helper-that-runs-a-command", "asyncio-loop"],
)
def test_each_route_to_a_process_is_closed_by_the_import_rule(tmp_path: Path, route: str) -> None:
    module = tmp_path / f"route_{abs(hash(route))}.py"
    module.write_text(route, encoding="utf-8")
    assert _opens_a_connection(module, names_as_data=True)


def test_the_imports_a_module_holding_names_may_use_load_and_start_nothing() -> None:
    assert not NAMES_AS_DATA_IMPORTS & NEVER_IMPORTED_WITH_NAMES
    assert not {module.split(".")[0] for module in NAMES_AS_DATA_IMPORTS} & NEVER_IMPORTED_WITH_NAMES


def test_a_module_holding_network_program_names_as_data_alone_has_no_finding(tmp_path: Path) -> None:
    module = tmp_path / "data_only_guard.py"
    module.write_text(
        "import re\n"
        "from autoscout.host_policy import url_host\n"
        "PROGRAMS = frozenset({'curl', 'wget'})\n"
        "def stop(program):\n"
        "    return program in PROGRAMS or program == 'ssh' or re.sub('/.*', '', program) == 'rsync'\n",
        encoding="utf-8",
    )

    assert _opens_a_connection(module, names_as_data=True) == []
    assert _opens_a_connection(module) == ["line 3: 'curl'", "line 3: 'wget'", "line 5: 'rsync'", "line 5: 'ssh'"]


def test_the_web_door_is_the_one_exempt_module_and_opens_the_connections() -> None:
    """The exemption names the door by path, so a door that moved or stopped opening would leave it pointing at nothing."""
    assert _opens_a_connection(WEB_DOOR), f"{_relative(WEB_DOOR)} no longer opens a connection; update WEB_DOOR"
    assert _relative(WEB_DOOR) not in ALLOWLIST


def test_the_stake_sees_openers_libraries_and_network_programs_and_nothing_else(tmp_path: Path) -> None:
    module = tmp_path / "example.py"
    module.write_text(
        '"""Mentions urlopen, requests and curl in a docstring, which is allowed."""\n'
        "import imaplib\n"
        "import socket\n"
        "import subprocess\n"
        "import urllib.parse\n"
        "from urllib.error import HTTPError, URLError\n"
        "from urllib.request import HTTPRedirectHandler, Request, urlopen\n"
        "import httpx\n"
        "from requests.adapters import HTTPAdapter\n"
        "def fetch(url, pkg):\n"
        "    request = Request(urllib.parse.urljoin(url, '/x'))\n"
        "    try:\n"
        "        return urlopen(request, timeout=5)\n"
        "    except (HTTPError, URLError, socket.timeout, imaplib.IMAP4.error):\n"
        "        return pkg().urlopen(request)\n"
        "def mail():\n"
        "    return imaplib.IMAP4_SSL('imap.example.test'), socket.socket()\n"
        "def run():\n"
        "    subprocess.run(['curl', '-s', 'https://example.test'], check=False)\n"
        "    return 'curl is a word here, not a program'\n",
        encoding="utf-8",
    )

    found = _opens_a_connection(module)

    assert found == [
        "line 7: urlopen",
        "line 8: httpx",
        "line 9: requests",
        "line 13: urlopen",
        "line 15: urlopen",
        "line 17: IMAP4_SSL",
        "line 17: socket.socket",
        "line 19: 'curl'",
    ]


# ── Host pacing is the door's alone (#1389) ──


def _uses_host_pacing(path: Path) -> list[str]:
    """Every use of host pacing in ``path``, as ``line N: what``, in line order: an import or the name."""
    return _uses_door_module(path, HOST_PACING_NAME)


def _uses_door_module(path: Path, name: str) -> list[str]:
    """Every use of the door's implementation module *name* in ``path``, as ``line N: what``: an import or the name."""
    module_name = f"autoscout.{name}"
    if not may_name(source_text(path), name):
        return []
    found: set[tuple[int, str]] = set()
    for node in ast.walk(source_tree(path)):
        if isinstance(node, ast.Import):
            found.update(
                (node.lineno, f"import {alias.name}")
                for alias in node.names
                if alias.name == module_name or alias.name.endswith(f".{name}")
            )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == module_name or module.split(".")[-1] == name:
                found.add((node.lineno, f"from {'.' * node.level}{module} import"))
            elif any(alias.name == name for alias in node.names):
                found.add((node.lineno, f"from {'.' * node.level}{module} import {name}"))
        elif isinstance(node, ast.Attribute) and node.attr == name:
            found.add((node.lineno, f".{name}"))
        elif isinstance(node, ast.Name) and node.id == name:
            found.add((node.lineno, name))
        elif isinstance(node, ast.Constant) and node.value == module_name:
            found.add((node.lineno, repr(module_name)))
    return [f"line {line}: {what}" for line, what in sorted(found)]


def test_only_the_web_door_uses_host_pacing() -> None:
    offenders = {
        _relative(path): found for path in _modules() if path != HOST_PACING and (found := _uses_host_pacing(path))
    }
    assert not offenders, (
        "These modules use host pacing (autoscout/host_pacing.py), which only the Web Door may: a request paced "
        "outside the door skips the Host Policy. Pace through the door instead: web_door.admit for a request the "
        "caller opens with the admission, web_door.send for one request, web_door.lease for a page run.\n"
        + "\n".join(f"  {module}: {', '.join(found)}" for module, found in sorted(offenders.items()))
    )


def test_the_host_pacing_rule_sees_every_import_and_use_and_nothing_else(tmp_path: Path) -> None:
    module = tmp_path / "example.py"
    module.write_text(
        '"""Mentions host_pacing and autoscout.host_pacing in a docstring, which is allowed."""\n'
        "import autoscout.host_pacing\n"
        "import autoscout.host_pacing as pacing\n"
        "from autoscout import host_pacing\n"
        "from autoscout.host_pacing import paced_key\n"
        "from . import host_pacing as relative\n"
        "from .host_pacing import lease_key\n"
        "import importlib\n"
        "from autoscout import web_door\n"
        "# host_pacing in a comment is allowed\n"
        "def pace(package):\n"
        "    with web_door.admit('https://example.test/', owner=object(), wait=print):\n"
        "        return package.host_pacing, importlib.import_module('autoscout.host_pacing'), 'host_pacing'\n",
        encoding="utf-8",
    )

    found = _uses_host_pacing(module)

    assert found == [
        "line 2: import autoscout.host_pacing",
        "line 3: import autoscout.host_pacing",
        "line 4: from autoscout import host_pacing",
        "line 5: from autoscout.host_pacing import",
        "line 6: from . import host_pacing",
        "line 7: from .host_pacing import",
        "line 13: 'autoscout.host_pacing'",
        "line 13: .host_pacing",
    ]


# ── Pacing across processes is the door's alone (#1391) ──

CROSS_PROCESS_PACING = PACKAGE / "cross_process_pacing.py"
CROSS_PROCESS_PACING_NAME = "cross_process_pacing"


def test_only_the_web_door_uses_pacing_across_processes() -> None:
    offenders = {
        _relative(path): found
        for path in _modules()
        if path != CROSS_PROCESS_PACING and (found := _uses_door_module(path, CROSS_PROCESS_PACING_NAME))
    }
    assert not offenders, (
        "These modules use the Web Door's pacing across processes (autoscout/cross_process_pacing.py), which only "
        "the door may: a request paced outside the door skips the Host Policy. Pace through the door instead: "
        "web_door.admit for a request the caller opens with the admission, web_door.send for one request, "
        "web_door.lease for a page run.\n"
        + "\n".join(f"  {module}: {', '.join(found)}" for module, found in sorted(offenders.items()))
    )


def test_the_web_door_uses_pacing_across_processes() -> None:
    """The rule names the module by path, so a module that moved would leave it pointing at nothing."""
    assert _uses_door_module(WEB_DOOR, CROSS_PROCESS_PACING_NAME)


def test_the_cross_process_rule_sees_an_import_from_a_collector(tmp_path: Path) -> None:
    module = tmp_path / "collector.py"
    module.write_text(
        "from autoscout import cross_process_pacing\n"
        "import autoscout.cross_process_pacing as shared\n"
        "def pace():\n"
        "    return cross_process_pacing.entry('kirkus')\n",
        encoding="utf-8",
    )

    assert _uses_door_module(module, CROSS_PROCESS_PACING_NAME) == [
        "line 1: from autoscout import cross_process_pacing",
        "line 2: import autoscout.cross_process_pacing",
        "line 4: cross_process_pacing",
    ]

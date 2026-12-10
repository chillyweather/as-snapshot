"""Shared fixtures for the offline suite.

The State Store backend the suite runs under (#1075) is chosen with
``pytest --state-backend json|sqlite`` (``json`` by default; ``./scripts/check
--state-backend sqlite`` passes it on). Under ``sqlite`` every test runs with
``AUTOSCOUT_STATE_BACKEND=sqlite``, so the commands and subprocesses it starts
open the SQLite backend on every state directory without a marker, and with
``AUTOSCOUT_STATE_DATABASE_DIR`` set to a directory of its own, so each test
gets its own databases outside the repository and parallel workers share
none. A test about the JSON backend's files carries
``@pytest.mark.json_backend_only("<why>")`` and is skipped under ``sqlite``.

Every pytest process (the controller and each xdist worker) works in a
temporary directory of its own, removed when the process ends (#1119): see
``pytest_configure``.

The autouse fixtures that give each test a directory of its own (the State
Store databases, the review cards snapshot, the Housedb cache, the Amazon list
history) take it from ``per_test_directory``, which makes it without scanning the
base temporary directory (#1341).

No test reaches a host other than this machine (#1387): see the socket
guard below ``pytest_configure``.
"""

from __future__ import annotations

import hashlib
import ipaddress
import itertools
import json
import os
import shutil
import socket
import stat
import tempfile
import traceback
from collections.abc import Callable
from collections.abc import Generator
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from autoscout.git_envelope import GIT_CEILING_DIRECTORIES_ENV
from autoscout.review_cards import CARDS_DIR_ENV as REVIEW_CARDS_DIR_ENV
from autoscout.state_store import JSON_BACKEND
from autoscout.state_store import STATE_BACKEND_ENV
from autoscout.state_store import STATE_BACKENDS
from autoscout.state_store import STATE_DATABASE_ENV
from autoscout.state_store.sqlite_location import DATABASE_DIR_ENV
from autoscout.state_store.sqlite_location import DEFAULT_DATABASE_DIR

STATE_BACKEND_OPTION = "--state-backend"
JSON_BACKEND_ONLY = "json_backend_only"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        STATE_BACKEND_OPTION,
        choices=STATE_BACKENDS,
        default=JSON_BACKEND,
        help="the State Store backend every test runs under (#1075); json by default",
    )


TEMPORARY_ROOT_ENV = "PYTEST_DEBUG_TEMPROOT"
# The log the Web Door's default-directory tripwire writes, shared by every pytest process of a run (#1391).
WEB_DOOR_TRIPWIRE_ENV = "AUTOSCOUT_TEST_WEB_DOOR_TRIPWIRE"
WEB_DOOR_DIR_NAME = "AUTOSCOUT_WEB_DOOR_DIR"
TEMPORARY_DIRECTORY_PREFIX = "autoscout-pytest-"


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        f"{JSON_BACKEND_ONLY}(reason): the test is about the JSON backend's files; skipped under --state-backend sqlite",
    )
    _use_own_temporary_directory(config)
    _web_door_files_in_own_temporary_directory(config)
    _install_socket_guard()


def pytest_unconfigure(config: pytest.Config) -> None:
    _remove_socket_guard()
    _restore_web_door_environment(config)
    _remove_own_temporary_directory(config)


def _web_door_files_in_own_temporary_directory(config: pytest.Config) -> None:
    """Keep the Web Door's files and role away from the machine for the whole process (#1391).

    The per-test fixture ``_web_door_files_outside_home`` gives each test a
    directory of its own; the environment set here covers what runs before
    it, such as a module-scoped fixture that runs a whole night, and every
    subprocess a test starts inherits it.

    The suite is checked by its own behaviour, not by looking at the
    machine's directory (where a real command may be writing meanwhile):
    ``cross_process_pacing.default_directory``, through which every
    resolution of the default goes, is replaced by a tripwire that records
    its caller to a log every pytest process of the run shares (the
    controller names it, the xdist workers inherit it) and answers a
    directory inside this process's own temporary directory.
    ``pytest_sessionfinish`` fails the run, naming the callers, when the
    tripwire fired.

    Its limit: it sees resolutions of the default directory in the pytest
    processes only. A subprocess a test starts with a rebuilt environment,
    without ``AUTOSCOUT_WEB_DOOR_DIR``, is not covered; that is why
    ``tests/web_door_child.py`` refuses to start without it.
    """
    from autoscout import cross_process_pacing

    names = (
        cross_process_pacing.WEB_DOOR_DIR_ENV,
        cross_process_pacing.MACHINE_ROLE_ENV,
        cross_process_pacing.SCHEDULED_START_ENV,
        WEB_DOOR_TRIPWIRE_ENV,
    )
    config.stash[_PREVIOUS_WEB_DOOR] = {name: os.environ.get(name) for name in names}
    own = config.stash[_OWN_TEMPORARY_DIRECTORY]
    os.environ[cross_process_pacing.WEB_DOOR_DIR_ENV] = str(own / "web-door")
    os.environ[cross_process_pacing.MACHINE_ROLE_ENV] = cross_process_pacing.RUN_SERVER
    # A scheduled start's variable from the shell would make the first use record a role; tests set it themselves.
    os.environ.pop(cross_process_pacing.SCHEDULED_START_ENV, None)
    os.environ.setdefault(WEB_DOOR_TRIPWIRE_ENV, str(own / "web-door-default-directory-calls.log"))
    log = Path(os.environ[WEB_DOOR_TRIPWIRE_ENV])
    config.stash[_DEFAULT_DIRECTORY] = cross_process_pacing.default_directory

    def tripwire() -> Path:
        caller = next(
            (
                frame
                for frame in reversed(traceback.extract_stack()[:-1])
                if not frame.filename.endswith(("cross_process_pacing.py", "contextlib.py"))
            ),
            None,
        )
        where = f"{caller.filename}:{caller.lineno} in {caller.name}" if caller is not None else "an unknown caller"
        test = os.environ.get("PYTEST_CURRENT_TEST", "outside a test")
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"{test}: {where}\n")
        return own / "web-door-default-tripwire"

    cross_process_pacing.default_directory = tripwire  # type: ignore[assignment]


def _restore_web_door_environment(config: pytest.Config) -> None:
    from autoscout import cross_process_pacing

    original = config.stash.get(_DEFAULT_DIRECTORY, None)
    if original is not None:
        cross_process_pacing.default_directory = original  # type: ignore[assignment]
    for name, value in config.stash.get(_PREVIOUS_WEB_DOOR, {}).items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def _default_directory_calls() -> list[str]:
    """What the tripwire in place of the Web Door's default directory recorded in this run."""
    path = os.environ.get(WEB_DOOR_TRIPWIRE_ENV, "")
    try:
        return Path(path).read_text(encoding="utf-8").splitlines() if path else []
    except FileNotFoundError:
        return []


# ── The socket guard (#1387) ──
#
# A test that connects to any address but this machine's fails. The guard
# replaces ``socket.socket.connect``, ``socket.socket.connect_ex`` and
# ``socket.getaddrinfo`` (and through them ``socket.create_connection``) once
# per pytest process (the controller and each xdist worker, which talk to each other
# over pipes, not sockets), so it costs one address check per call and
# nothing per test that makes none. Loopback addresses, ``localhost`` and
# Unix-domain sockets pass through: the suite's own servers listen on
# 127.0.0.1. A name lookup of another host is refused too, since resolving a
# name already reaches the network.
#
# A refused call raises ``OutsideConnectionRefused`` (an ``OSError``) before
# any packet leaves, and is also recorded: much of the package catches
# ``OSError`` and reports a source failure, so a refusal the code under test
# swallows would otherwise pass. The test fails when its call phase ends, or
# at teardown for an attempt made there.
#
# The replays (``night_replay.refuse_outside_calls``,
# ``taped_replay.refusing_outside_machine``) and tests that watch the socket
# functions save what they find, put their own in front and restore it, so
# they wrap the guard and leave it in place. The guard works inside the pytest
# process only: a subprocess a test starts runs without it.

SOCKET_GUARD_ADVICE = (
    "No test may reach a real host. Give the code under test a fake transport through the seam it takes "
    "(an injected opener, transport, client or fetch function), or patch the opener it calls, so the "
    "request never opens a socket. Loopback addresses, localhost and Unix sockets are allowed."
)


class OutsideConnectionRefused(OSError):
    """A test tried to reach a host other than this machine; the guard refused before connecting."""


_OUTSIDE_ATTEMPTS: list[str] = []
_GUARDED: list[tuple[Any, str, Any]] = []


def _this_machine(host: object) -> bool:
    if host is None:
        return True
    text = host.decode("utf-8", "replace") if isinstance(host, bytes) else str(host)
    text = text.strip().lower().rstrip(".")
    if text in {"", "localhost"}:
        return True
    try:
        return ipaddress.ip_address(text.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _on_this_machine(family: object, address: object) -> bool:
    if family == getattr(socket, "AF_UNIX", None) or isinstance(address, str | bytes):
        return True
    return isinstance(address, tuple) and bool(address) and _this_machine(address[0])


def _refuse(attempt: str) -> OutsideConnectionRefused:
    _OUTSIDE_ATTEMPTS.append(attempt)
    return OutsideConnectionRefused(f"the test socket guard refused {attempt}. {SOCKET_GUARD_ADVICE}")


def _shown(address: object) -> str:
    if isinstance(address, tuple) and len(address) >= 2:
        return f"{address[0]}:{address[1]}"
    return repr(address)


def _install_socket_guard() -> None:
    if _GUARDED:
        return
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo

    def guarded_connect(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _on_this_machine(self.family, address):
            raise _refuse(f"a connection to {_shown(address)}")
        return connect(self, address, *args, **kwargs)

    def guarded_connect_ex(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
        if not _on_this_machine(self.family, address):
            raise _refuse(f"a connection to {_shown(address)}")
        return connect_ex(self, address, *args, **kwargs)

    def guarded_getaddrinfo(
        host: Any, port: Any, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> Any:
        if not _this_machine(host):
            # An address written as numbers is read without asking any resolver
            # (``AI_NUMERICHOST``), so only a name is refused; the connection
            # to the address is refused by ``connect``.
            try:
                getaddrinfo(host, port, family, type, proto, flags | socket.AI_NUMERICHOST)
            except socket.gaierror:
                raise _refuse(f"a lookup of the host name {host!r}") from None
        return getaddrinfo(host, port, family, type, proto, flags)

    # ``socket.create_connection`` is covered through these two: it looks the
    # host up with ``socket.getaddrinfo`` and connects with
    # ``socket.socket.connect``, both read at call time. Leaving it alone
    # keeps a test that replaces ``getaddrinfo`` with its own resolver in
    # charge of what a lookup answers.
    for owner, name, guard in (
        (socket.socket, "connect", guarded_connect),
        (socket.socket, "connect_ex", guarded_connect_ex),
        (socket, "getaddrinfo", guarded_getaddrinfo),
    ):
        # ``connect`` and ``connect_ex`` are inherited from ``_socket.socket``;
        # ``None`` marks a name to delete again rather than set back.
        _GUARDED.append((owner, name, vars(owner).get(name)))
        setattr(owner, name, guard)


def _remove_socket_guard() -> None:
    while _GUARDED:
        owner, name, original = _GUARDED.pop()
        if original is None:
            delattr(owner, name)
        else:
            setattr(owner, name, original)


def _fail_on_outside_attempts(phase: str) -> None:
    if not _OUTSIDE_ATTEMPTS:
        return
    attempts = list(dict.fromkeys(_OUTSIDE_ATTEMPTS))
    _OUTSIDE_ATTEMPTS.clear()
    pytest.fail(
        f"The test tried to reach a host other than this machine ({phase}): {'; '.join(attempts)}. "
        f"{SOCKET_GUARD_ADVICE}",
        pytrace=False,
    )


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    _OUTSIDE_ATTEMPTS.clear()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Generator[None, None, None]:
    try:
        result = yield
    except BaseException:
        _OUTSIDE_ATTEMPTS.clear()
        raise
    _fail_on_outside_attempts("during setup or the test")
    return result


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, None, None]:
    result = yield
    _fail_on_outside_attempts("during setup or teardown")
    return result


def _use_own_temporary_directory(config: pytest.Config) -> None:
    """Point ``tempfile`` and ``TMPDIR`` at a directory this process owns (#1119).

    Production lock files are named after the paths they guard and live in
    the system's temporary directory, and every test guards paths of its own,
    so each run used to leave thousands of lock files (and anything else a
    test wrote to the temporary directory) behind. Here everything the
    process and its subprocesses put in the temporary directory goes into one
    directory that ``pytest_unconfigure`` removes. xdist workers inherit
    ``TMPDIR`` and make their own directory inside the controller's.

    pytest's own ``tmp_path`` root stays where it was (``PYTEST_DEBUG_TEMPROOT``),
    so a failed test's ``tmp_path`` is kept as before. What a test wrote with
    ``tempfile`` directly (``mkdtemp``, ``TemporaryDirectory``, a quarantine
    under ``gettempdir()``) is removed with the directory, pass or fail. A
    killed pytest process leaves its directory behind.
    """
    config.stash[_PREVIOUS_TEMPORARY] = {name: os.environ.get(name) for name in (TEMPORARY_ROOT_ENV, "TMPDIR")}
    config.stash[_PREVIOUS_TEMPDIR] = tempfile.tempdir
    os.environ.setdefault(TEMPORARY_ROOT_ENV, tempfile.gettempdir())
    own = Path(tempfile.mkdtemp(prefix=TEMPORARY_DIRECTORY_PREFIX)).resolve()
    config.stash[_OWN_TEMPORARY_DIRECTORY] = own
    os.environ["TMPDIR"] = str(own)
    tempfile.tempdir = str(own)


def _remove_own_temporary_directory(config: pytest.Config) -> None:
    own = config.stash.get(_OWN_TEMPORARY_DIRECTORY, None)
    if own is None:
        return
    for name, value in config.stash[_PREVIOUS_TEMPORARY].items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    tempfile.tempdir = config.stash[_PREVIOUS_TEMPDIR]
    try:
        remove_tree(own)
    except OSError as error:
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None:
            reporter.write_line(f"could not remove the run's temporary directory {own}: {error}", yellow=True)


def remove_tree(root: Path) -> None:
    """Remove *root*, including what a test left read-only or locked down.

    Only a permission error is repaired, only below *root*, and each path at
    most once; any other error, or a second failure, is raised.
    """
    repaired: set[str] = set()

    def make_writable_and_retry(function: Callable[..., object], path: str, error: BaseException) -> None:
        if isinstance(error, FileNotFoundError):
            return
        target = Path(path)
        if not isinstance(error, PermissionError) or path in repaired or not _strictly_below(target, root):
            raise error
        repaired.add(path)
        if target.parent != root:
            os.chmod(target.parent, stat.S_IRWXU)
        if target.is_dir() and not target.is_symlink():
            os.chmod(target, stat.S_IRWXU)
            shutil.rmtree(target, onexc=make_writable_and_retry)
        else:
            target.unlink()

    shutil.rmtree(root, onexc=make_writable_and_retry)


def _strictly_below(path: Path, root: Path) -> bool:
    return path != root and path.is_relative_to(root)


_OWN_TEMPORARY_DIRECTORY = pytest.StashKey[Path]()
_PREVIOUS_TEMPORARY = pytest.StashKey[dict[str, str | None]]()
_PREVIOUS_TEMPDIR = pytest.StashKey[str | None]()
_PREVIOUS_WEB_DOOR = pytest.StashKey[dict[str, str | None]]()


def _default_databases() -> set[str]:
    if not DEFAULT_DATABASE_DIR.is_dir():
        return set()
    return {path.name for path in DEFAULT_DATABASE_DIR.iterdir()}


def pytest_sessionstart(session: pytest.Session) -> None:
    session.config.stash[_DEFAULT_DATABASES] = _default_databases()


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Fail a run that left a database in ``data/state-store/`` (#1075) or resolved the machine's Web Door directory (#1391).

    The tripwire's log is read by the controller alone (an xdist worker has ``workerinput``).
    """
    added = _default_databases() - session.config.stash.get(_DEFAULT_DATABASES, set())
    calls = [] if hasattr(session.config, "workerinput") else sorted(set(_default_directory_calls()))
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if added:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if reporter is not None:
            reporter.write_line(
                "the test run left state databases in data/state-store/: " + ", ".join(sorted(added)), red=True
            )
    if calls:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        if reporter is not None:
            reporter.write_line(
                "the test run resolved the machine-local Web Door directory ~/.local/state/autoscout/web-door/ "
                f"(set {WEB_DOOR_DIR_NAME} for the code under test):\n  " + "\n  ".join(calls),
                red=True,
            )


_DEFAULT_DATABASES = pytest.StashKey[set[str]]()
_DEFAULT_DIRECTORY = pytest.StashKey[Callable[[], Path]]()


# One root per base temporary directory and name, made once per process with
# ``mktemp``, and the next free number for the directories below the roots.
# ``mktemp`` itself lists the whole base temporary directory to find its next
# number, and nothing is removed during a run, so calling it for every test
# made each call slower than the last: the four per-test directories alone
# cost the suite minutes (#1341).
_TEST_DIRECTORY_ROOTS: dict[tuple[Path, str], Path] = {}
_TEST_DIRECTORY_NUMBERS = itertools.count()


def per_test_directory(tmp_path_factory: pytest.TempPathFactory, name: str) -> Path:
    """Make a new empty directory for one test, below this process's root for *name*.

    Its mode is 0o700, the mode ``mktemp`` gives, so a test that checks a
    private directory's parent sees what it would see under ``mktemp``.
    """
    key = (tmp_path_factory.getbasetemp(), name)
    root = _TEST_DIRECTORY_ROOTS.get(key)
    if root is None:
        root = _TEST_DIRECTORY_ROOTS[key] = tmp_path_factory.mktemp(name)
    own = root / str(next(_TEST_DIRECTORY_NUMBERS))
    own.mkdir(mode=0o700)
    return own


@pytest.fixture(scope="session")
def state_backend(request: pytest.FixtureRequest) -> str:
    """The State Store backend this run selects for every test (``--state-backend``)."""
    return str(request.config.getoption(STATE_BACKEND_OPTION))


@pytest.fixture(autouse=True)
def _select_state_backend(
    request: pytest.FixtureRequest,
    state_backend: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """Select the run's State Store backend for this test and nothing a developer's shell exported.

    Under SQLite the test's default databases live in a directory of its own,
    so no test sees another's database and nothing is written under the
    repository. The selection has its own ``MonkeyPatch``, so a test that
    calls ``monkeypatch.undo()`` keeps it.
    """
    marker = request.node.get_closest_marker(JSON_BACKEND_ONLY)
    if state_backend != JSON_BACKEND and marker is not None:
        pytest.skip(f"JSON backend only: {marker.args[0] if marker.args else marker.kwargs.get('reason', '')}")
    with pytest.MonkeyPatch.context() as patch:
        for name in (STATE_BACKEND_ENV, STATE_DATABASE_ENV, DATABASE_DIR_ENV):
            patch.delenv(name, raising=False)
        if state_backend != JSON_BACKEND:
            patch.setenv(STATE_BACKEND_ENV, state_backend)
            patch.setenv(DATABASE_DIR_ENV, str(per_test_directory(tmp_path_factory, "state-databases")))
        yield


@pytest.fixture(autouse=True)
def _review_cards_outside_repository(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep every review cards snapshot a render writes out of the repository's ``data/`` (#1198).

    Its own ``MonkeyPatch``, so a test that calls ``monkeypatch.undo()`` keeps it.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(REVIEW_CARDS_DIR_ENV, str(per_test_directory(tmp_path_factory, "review-cards")))
        yield


@pytest.fixture(autouse=True)
def _no_repository_above_temporary_directories(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop every repository lookup at the system's temporary directory (#1099).

    A test that builds its files in a temporary directory expects no
    repository above them. A stray ``.git`` in the temporary directory itself
    (left by any tool that ran ``git init`` there) would otherwise be taken
    for the repository by ``resolve_repo_root`` and by every ``git`` command
    the test starts. A repository a test creates below it is still found.
    Both this process's own temporary directory and the root that holds
    ``tmp_path`` are ceilings (#1119).
    """
    ceilings = dict.fromkeys(
        str(Path(directory).resolve()) for directory in (tempfile.gettempdir(), os.environ[TEMPORARY_ROOT_ENV])
    )
    monkeypatch.setenv(GIT_CEILING_DIRECTORIES_ENV, os.pathsep.join(ceilings))


# Live grounded discovery is configured through the environment. A developer
# machine that exports these keeps them in the pytest process, where they make
# ``weekly_adapters`` build the real production enrichment against a temporary
# repository that holds no ``configs`` directory. The suite is offline by
# contract, so no test may inherit them.
LIVE_DISCOVERY_ENV_VARS = (
    "AUTOSCOUT_GROUNDED_DISCOVERY_ENDPOINT",
    "AUTOSCOUT_SEARCH_API_KEY",
)


@pytest.fixture(autouse=True)
def _clear_live_discovery_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clear live discovery configuration before every test.

    A test that needs one of these sets it with ``monkeypatch.setenv``, which
    still wins because this fixture runs first. Without the clear, the suite
    passes in CI and fails on any machine that runs the search adapter.
    """
    for name in LIVE_DISCOVERY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _clear_typesafe_credential(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Hide the operator's TypeSafe key from every test (issue #725).

    The weekly command binds the live editorial-fit shadow stage, which reads
    the key from the environment or the operator's key file. Without a key
    the stage makes no call, so no test can spend vendor quota by accident.
    """
    from autoscout import jev_adapter

    monkeypatch.delenv(jev_adapter.JEV_API_KEY_ENV, raising=False)
    monkeypatch.setattr(jev_adapter, "JEV_API_KEY_FILE", tmp_path_factory.getbasetemp() / "no-typesafe.env")


@pytest.fixture(autouse=True)
def _hide_model_api_keys(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Hide the operator's model keys and the OpenCode CLI from every test (issue #1065).

    The repository's extraction and description pins are on OpenCode Go, so
    a test that builds an agent from them would otherwise send a paid request on a
    machine that holds the key.  A test that needs a key passes its own file.
    """
    from autoscout import model_client

    hidden = tmp_path_factory.getbasetemp()
    monkeypatch.setattr(model_client, "CLAUDE_KEY_FILE", hidden / "no-claude.env")
    monkeypatch.setattr(model_client, "OPENCODE_KEY_FILE", hidden / "no-opencode.env")
    # No test may start the real OpenCode CLI or hand it the operator's Exa key
    # (#1065): the binary lookup and the key file point nowhere unless a test
    # injects its own fake.
    monkeypatch.setattr(model_client, "OPENCODE_CLI_NAME", "autoscout-test-no-opencode")
    monkeypatch.setattr(model_client, "OPENCODE_CLI_FALLBACK", hidden / "no-opencode-bin" / "opencode")
    monkeypatch.setattr(model_client, "OPENCODE_CLI_AUTOSCOUT_COPY", hidden / "no-autoscout-opencode" / "opencode")
    monkeypatch.setattr(model_client, "EXA_KEY_FILE", hidden / "no-exa.env")


@pytest.fixture(autouse=True)
def _hide_housedb_configuration(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Hide the operator's Housedb configuration from every test and every subprocess it starts (#1238).

    The doctor checks Housedb whenever it is configured, and the run server holds
    ``~/.config/autoscout/housedb.env``. The key file is pointed at a path that
    does not exist through the environment, so a ``doctor`` subprocess sees no
    Housedb either. A test that needs Housedb sets its own file or variables.

    The cache of Ourhouse's rights requests (#1241) is pointed at an empty
    directory of the test's own, so no test, and no subprocess it starts,
    reads or replaces a real cache on a developer's machine.
    """
    from autoscout import housedb_client
    from autoscout import housedb_rights_cache

    for name in (housedb_client.BASE_URL_NAME, housedb_client.TOKEN_NAME, housedb_client.INTERFACE_NAME):
        monkeypatch.delenv(name, raising=False)
    hidden = tmp_path_factory.getbasetemp() / "no-housedb.env"
    monkeypatch.setenv(housedb_client.HOUSEDB_ENV_FILE_ENV, str(hidden))
    monkeypatch.setattr(housedb_client, "HOUSEDB_ENV_FILE", hidden)
    monkeypatch.setenv(housedb_rights_cache.CACHE_DIR_ENV, str(per_test_directory(tmp_path_factory, "housedb-cache")))


@pytest.fixture(autouse=True)
def _no_published_review_page(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Point the review page's source link at nothing, so no render publishes into the real served folder (#1355).

    A test about publishing points it at its own review. Its own ``MonkeyPatch``,
    so a test that calls ``monkeypatch.undo()`` keeps it.
    """
    from autoscout import review_page

    with pytest.MonkeyPatch.context() as patch:
        hidden = per_test_directory(tmp_path_factory, "review-page") / "no-source-link"
        patch.setattr(review_page, "REVIEW_SOURCE_LINK", hidden)
        yield


@pytest.fixture(autouse=True)
def _amazon_list_history_outside_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep every Amazon list history a test opens, and every subprocess's, in a directory of its own (#1319).

    Its own ``MonkeyPatch``, so a test that calls ``monkeypatch.undo()`` keeps it.
    """
    from autoscout import amazon_list_history

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(amazon_list_history.HISTORY_DIR_ENV, str(per_test_directory(tmp_path_factory, "amazon-lists")))
        yield


@pytest.fixture(autouse=True)
def _forget_paced_hosts() -> Iterator[None]:
    """Start every test with no earlier request to any host (#1316), no Web Door cap counted (#1388), no site refusal remembered (#1393).

    The per-host pacing gate holds for the whole process, so without this a
    synthetic site one test requested would make the next test's first
    request to it wait out the declared delay.
    """
    from autoscout import host_pacing
    from autoscout import web_door
    from autoscout.source_collectors.agent_fetch import forget_host_refusals

    host_pacing.reset()
    web_door.reset()
    forget_host_refusals()
    yield
    host_pacing.reset()
    web_door.reset()
    forget_host_refusals()


@pytest.fixture(autouse=True)
def _web_door_files_outside_home(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep the Web Door's files across processes in a directory of the test's own, and fix the machine's role (#1391).

    ``AUTOSCOUT_WEB_DOOR_DIR`` points at an empty per-test directory, so no
    test, and no subprocess it starts with the environment, reads or writes
    the machine-local ``~/.local/state/autoscout/web-door/``, and no test sees
    another's last request or cap count. The layer's in-process decisions are
    forgotten (``web_door.reset``, also called by ``_forget_paced_hosts``).

    A fixture and not a refusal in production code: the door cannot tell a
    test from a run, and a door that refused its default directory would be
    wrong on every machine. The tripwire set in ``pytest_configure`` fails a
    run that resolved the default directory, and a test checks that the
    resolved directory is this one.

    The role is ``run-server`` for every test (``AUTOSCOUT_MACHINE_ROLE``):
    the tests that send to the Amazon and PW entries through a fake transport
    were written before the run-server-only flag took effect and stay as they
    are. A role test sets the role itself. ``AUTOSCOUT_REPORT_RECORD`` (a
    scheduled start) is removed, so no test records a role by accident; a
    test about a scheduled start sets it. Its own ``MonkeyPatch``, so a test
    that calls ``monkeypatch.undo()`` keeps it.
    """
    from autoscout import cross_process_pacing

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(cross_process_pacing.WEB_DOOR_DIR_ENV, str(per_test_directory(tmp_path_factory, "web-door")))
        patch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, cross_process_pacing.RUN_SERVER)
        patch.delenv(cross_process_pacing.SCHEDULED_START_ENV, raising=False)
        cross_process_pacing.reset()
        yield
        cross_process_pacing.reset()


@pytest.fixture
def door_seam(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The Web Door's transport for the test (#1393): the one seam for every page a collector or the probe reads.

    See ``tests/door_fakes.DoorSeam``: ``door_seam.opener(fake)`` for a fake
    called as ``urlopen(request, timeout=...)``, ``door_seam.transport(fake)``
    for one called as the door's transport.
    """
    from tests.door_fakes import DoorSeam

    return DoorSeam(monkeypatch)


@pytest.fixture
def pacing_clock(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A host-pacing clock that the test's fake pause moves (#1389); see ``tests/pacing_clock.py``."""
    from tests.pacing_clock import install

    return install(monkeypatch)


@pytest.fixture
def amazon_waits_on_a_virtual_clock(pacing_clock: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Since #1393 an Amazon Charts source's two requests wait the Host Policy's Amazon delay (90 s) apart.

    The wait moves the pacing clock instead of sleeping, so the door computes
    what it computes in a run and only the waiting is gone.
    """
    from autoscout import list_page_run
    from tests.pacing_clock import moving_pause

    monkeypatch.setattr(list_page_run, "default_pause", moving_pause)
    return pacing_clock


# The pin file before #1065 moved extraction: every entry on the Codex CLI.
CODEX_CLI_PIN_DOCUMENT = {
    "backend": "codex-cli",
    "extraction": {"model": "gpt-5.6-luna", "reasoning_effort": "medium"},
    "description": {"model": "gpt-5.6-luna", "reasoning_effort": "medium"},
}


@pytest.fixture
def pin_on_codex_cli(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Point the default pin file at one with every entry on the Codex CLI.

    For tests of the Codex CLI path (its command, feature policy, follow-up,
    Stage 0 exec probe, the description-pin clients) that build the agent or
    the probe from the default pin: since #1065 the repository's extraction
    and description pins are on OpenCode Go.
    """
    from autoscout import codex_model_pin

    pin_file = tmp_path_factory.mktemp("codex-cli-pin") / "codex-model-pin.json"
    pin_file.write_text(json.dumps(CODEX_CLI_PIN_DOCUMENT), encoding="utf-8")
    monkeypatch.setattr(codex_model_pin, "DEFAULT_PIN_PATH", pin_file)
    return pin_file


@pytest.fixture
def calibration_run_factory() -> Callable[[Path, int], tuple[Path, Path, list[dict[str, Any]]]]:
    """Create a deterministic local calibration run with captured work items."""

    def create(tmp_path: Path, source_count: int = 2) -> tuple[Path, Path, list[dict[str, Any]]]:
        run_dir = tmp_path / "run"
        output_dir = tmp_path / "diagnostics"
        run_dir.mkdir()
        items: list[dict[str, Any]] = []
        for index in range(source_count):
            url = f"https://example.test/source-{index}"
            capture = run_dir / f"capture-{index}.json"
            capture.write_text(
                json.dumps({"source_name": f"Source {index}", "source_url": url, "html": ""}),
                encoding="utf-8",
            )
            items.append(
                {
                    "source_name": f"Source {index}",
                    "source_family": "media",
                    "source_url": url,
                    "capture_file": capture.name,
                    "expected_extraction_file": f"result-{index}.json",
                    "operation_id": "operation",
                    "capture_sha256": hashlib.sha256(capture.read_bytes()).hexdigest(),
                }
            )
        (run_dir / "codex-extraction-worklist.json").write_text(
            json.dumps({"operation_id": "operation", "work_items": items}),
            encoding="utf-8",
        )
        return run_dir, output_dir, items

    return create

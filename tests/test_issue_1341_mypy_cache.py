"""A checkout's Mypy cache is its own, seeded from another worktree's without trusting it (#1341).

Mypy reuses an entry without reading the source when the recorded path, size
and modification second match the file (autoscout/mypy_cache.py says how that
lets one checkout pass on another's result). The tests that run the real Mypy
build that case with a package of two tiny files. Mypy runs cold once, on a
well-typed checkout, and every test starts from a copy of that cache, so each
of their runs checks only the package. What a seed's entries record is
asserted on the SQLite file.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import types
from collections.abc import Iterator
from pathlib import Path

import pytest
from librt.internal import ReadBuffer
from mypy.cache import CacheMeta

from autoscout.mypy_cache import CACHE_NAME
from autoscout.mypy_cache import ROOT_FILE
from autoscout.mypy_cache import UNTRUSTED_PATH
from autoscout.mypy_cache import main
from autoscout.mypy_cache import seed
from autoscout.mypy_cache import seed_candidates

# Same length, same modification time; the second assigns a str to an int.
WELL_TYPED = "x: int = 111\n"
ILL_TYPED = 'x: int = "1"\n'
SAME_SECOND = 1_767_225_600
TYPE_ERROR = 'expression has type "str", variable has type "int"'


def _checkout(path: Path, module: str | None) -> Path:
    """A checkout with ``pkg/__init__.py`` and, unless ``module`` is None, ``pkg/m.py``."""
    package = path / "pkg"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    if module is not None:
        _write_module(path, module)
    os.utime(package / "__init__.py", (SAME_SECOND, SAME_SECOND))
    return path


def _write_module(checkout: Path, module: str) -> None:
    (checkout / "pkg" / "m.py").write_text(module, encoding="utf-8")
    os.utime(checkout / "pkg" / "m.py", (SAME_SECOND, SAME_SECOND))


def _mypy(checkout: Path, cache: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "mypy", "--no-error-summary", "--cache-dir", str(cache), str(checkout / "pkg")],
        cwd=checkout,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


@pytest.fixture(scope="module")
def well_typed(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """A checkout holding ``WELL_TYPED`` and the cache Mypy wrote for it: the one cold run of this file."""
    checkout = _checkout(tmp_path_factory.mktemp("well-typed"), WELL_TYPED)
    assert _mypy(checkout, checkout / "cache").returncode == 0
    return checkout, checkout / "cache"


@pytest.fixture
def checked(well_typed: tuple[Path, Path]) -> Iterator[Path]:
    """The well-typed checkout, its module restored after a test that rewrites it."""
    checkout, _ = well_typed
    yield checkout
    _write_module(checkout, WELL_TYPED)


def _source_cache(common: Path, checkout: Path, well_typed: tuple[Path, Path]) -> Path:
    """``common``'s own Mypy cache: the one Mypy wrote for the well-typed checkout, recorded as written for it."""
    cache = common / CACHE_NAME
    shutil.copytree(well_typed[1], cache)
    (cache / ROOT_FILE).write_text(f"{checkout}\n", encoding="utf-8")
    return cache


def _snapshot(cache: Path) -> dict[str, bytes]:
    """Every file of ``cache`` with its bytes, but the index SQLite adds beside a database it reads.

    A write-ahead log SQLite leaves there must be empty: nothing was written through it.
    """
    files = {str(path.relative_to(cache)): path.read_bytes() for path in sorted(cache.rglob("*")) if path.is_file()}
    assert all(not data for name, data in files.items() if name.endswith(".db-wal"))
    return {name: data for name, data in files.items() if not name.endswith((".db-shm", ".db-wal"))}


def test_a_seeded_cache_finds_the_error_the_other_checkout_does_not_have(
    tmp_path: Path, well_typed: tuple[Path, Path]
) -> None:
    assert len(WELL_TYPED) == len(ILL_TYPED)
    main_checkout, common = well_typed[0], tmp_path
    worktree = _checkout(tmp_path / "wt", ILL_TYPED)
    main_cache = _source_cache(common, main_checkout, well_typed)
    before = _snapshot(main_cache)
    worktree_cache = common / "worktrees" / "wt" / CACHE_NAME

    assert seed(worktree_cache, str(worktree), common) == main_cache

    first = _mypy(worktree, worktree_cache)
    assert first.returncode == 1 and TYPE_ERROR in first.stdout
    # Mypy recorded what it checked; the next run reads its own entries and still finds the error.
    second = _mypy(worktree, worktree_cache)
    assert second.returncode == 1 and second.stdout == first.stdout
    # And the main checkout's own cache, the one Mypy wrote for it, is left byte for byte as it was.
    assert _snapshot(main_cache) == before


def test_a_seeded_entry_that_names_this_checkouts_own_path_is_checked_too(
    tmp_path: Path, well_typed: tuple[Path, Path], checked: Path
) -> None:
    """A seeds B; B has no pkg/m.py, so its runs keep A's entry; A, its cache gone, is seeded back from B."""
    a, b, common = checked, _checkout(tmp_path / "b", None), tmp_path
    a_cache = _source_cache(common, a, well_typed)
    b_cache = common / "worktrees" / "b" / CACHE_NAME
    assert seed(b_cache, str(b), common) == a_cache
    assert _mypy(b, b_cache).returncode == 0

    shutil.rmtree(a_cache)
    _write_module(a, ILL_TYPED)
    assert seed(a_cache, str(a), common) == b_cache

    result = _mypy(a, a_cache)
    assert result.returncode == 1 and TYPE_ERROR in result.stdout


def _rows(database: Path) -> dict[str, bytes]:
    with sqlite3.connect(database) as connection:
        rows = dict(connection.execute("select path, data from files2").fetchall())
    connection.close()
    return rows


def _meta(data: bytes) -> CacheMeta:
    meta = CacheMeta.read(ReadBuffer(data[2:]), data_file="")
    assert meta is not None
    return meta


def test_every_module_entry_of_a_seed_records_a_path_no_file_has(tmp_path: Path, well_typed: tuple[Path, Path]) -> None:
    common = tmp_path / "git"
    source = common / CACHE_NAME
    shutil.copytree(well_typed[1], source)
    (database,) = source.glob("*/cache.db")
    with sqlite3.connect(database) as connection:
        connection.executemany(
            "insert into files2 (path, mtime, data) values (?, 0, ?)",
            [
                ("unreadable.meta.ff", b"\x00\x00"),
                ("j.meta.json", json.dumps({"path": "/elsewhere/j.py", "mtime": 1}).encode()),
                ("@deps.meta.json", b'{"snapshot": {}}'),
            ],
        )
    connection.close()
    before = _rows(database)
    target = common / "worktrees" / "new" / CACHE_NAME

    assert seed(target, "/here", common) == source

    after = _rows(next(target.glob("*/cache.db")))
    modules = [name for name in before if name.endswith(".meta.ff") and name != "unreadable.meta.ff"]
    assert len(modules) > 10 and "builtins.meta.ff" in modules
    for name in modules:
        seeded, original = _meta(after[name]), _meta(before[name])
        assert seeded.path == UNTRUSTED_PATH
        seeded.path = original.path
        assert seeded.serialize() == original.serialize()
    assert "unreadable.meta.ff" not in after
    assert json.loads(after["j.meta.json"]) == {"path": UNTRUSTED_PATH, "mtime": 1}
    assert after["@deps.meta.json"] == before["@deps.meta.json"]
    assert {name: data for name, data in after.items() if ".meta." not in name} == {
        name: data for name, data in before.items() if ".meta." not in name
    }


def test_the_seed_is_the_cache_written_last_and_never_one_written_for_this_checkout(tmp_path: Path) -> None:
    common = tmp_path / "git"
    target = common / "worktrees" / "new" / CACHE_NAME
    caches = {}
    for second, name, root in [(100, "old", "/elsewhere/old"), (300, "same-place", "/here"), (200, "recent", None)]:
        cache = common / "worktrees" / name / CACHE_NAME
        (cache / "3.12").mkdir(parents=True)
        (cache / "3.12" / "entry").write_text(name, encoding="utf-8")
        if root:
            (cache / ROOT_FILE).write_text(root + "\n", encoding="utf-8")
        for file in cache.rglob("*"):
            os.utime(file, (second, second))
        caches[name] = cache

    assert seed_candidates(common, target, "/here") == [caches["recent"], caches["old"]]
    assert seed(target, "/here", common) == caches["recent"]
    assert (target / "3.12" / "entry").read_text(encoding="utf-8") == "recent"
    assert (target / ROOT_FILE).read_text(encoding="utf-8") == "/here\n"
    # A cache that exists is left as it is.
    assert seed(target, "/here", common) is None


def test_a_sqlite_cache_is_copied_whole(tmp_path: Path) -> None:
    common = tmp_path / "git"
    source = common / CACHE_NAME / "3.12"
    source.mkdir(parents=True)
    with sqlite3.connect(source / "cache.db") as database:
        database.execute("create table files2 (path text, data blob)")
        database.execute("insert into files2 values ('pkg/m.meta', x'01')")
    database.close()
    target = common / "worktrees" / "new" / CACHE_NAME

    assert seed(target, "/here", common) == common / CACHE_NAME

    copied = sqlite3.connect(target / "3.12" / "cache.db")
    try:
        assert copied.execute("select path from files2").fetchall() == [("pkg/m.meta",)]
    finally:
        copied.close()


def test_a_seed_held_under_an_exclusive_lock_is_given_up_within_the_deadline(tmp_path: Path) -> None:
    """A Mypy run in another worktree can hold its database locked; the fresh worktree starts empty instead of waiting."""
    common = tmp_path / "git"
    source = common / CACHE_NAME / "3.12"
    source.mkdir(parents=True)
    seconds = 0.2
    holder = sqlite3.connect(source / "cache.db", isolation_level=None)
    try:
        holder.execute("create table files2 (path text, data blob)")
        holder.execute("insert into files2 values ('pkg/m.meta', x'01')")
        holder.execute("begin exclusive")
        holder.execute("insert into files2 values ('pkg/n.meta', x'02')")
        target = common / "worktrees" / "new" / CACHE_NAME

        # In a thread of its own: without a deadline the copy would wait for the lock without end.
        seeded: list[Path | None] = []
        seeding = threading.Thread(target=lambda: seeded.append(seed(target, "/here", common, seconds)), daemon=True)
        started = time.monotonic()
        seeding.start()
        seeding.join(timeout=seconds + 5)
        elapsed = time.monotonic() - started
        assert not seeding.is_alive(), "the seed waited for the lock past its deadline"
    finally:
        holder.close()

    assert seeded == [None]
    assert elapsed < seconds + 3
    # No partial copy, and no staging directory beside where the cache goes.
    assert not target.exists()
    assert sorted(path.name for path in target.parent.iterdir()) == []


def test_a_cache_that_was_not_seeded_starts_with_only_the_record_of_its_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "git" / "worktrees" / "new" / CACHE_NAME

    assert main([str(target), "/here", str(tmp_path / "git")]) == 0

    assert capsys.readouterr().out.strip() == "Mypy cache not seeded"
    assert sorted(path.name for path in target.iterdir()) == [ROOT_FILE]
    assert (target / ROOT_FILE).read_text(encoding="utf-8") == "/here\n"


def _file_cache(common: Path) -> Path:
    """A clone-wide cache kept as files (--no-sqlite-cache), with one module entry."""
    source = common / CACHE_NAME / "3.12"
    source.mkdir(parents=True)
    (source / "pkg.meta.ff").write_bytes(b"\x00\x00entry")
    return common / CACHE_NAME


@pytest.mark.parametrize("module", ["librt.internal", "mypy.cache"])
def test_a_mypy_whose_cache_reader_does_not_import_leaves_no_seed_behind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, module: str
) -> None:
    common = tmp_path / "git"
    _file_cache(common)
    monkeypatch.setitem(sys.modules, module, None)  # what a Mypy that moved it gives
    target = common / "worktrees" / "new" / CACHE_NAME

    assert main([str(target), "/here", str(common)]) == 0

    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("Mypy's cache reader did not import: ") and out[1:] == ["Mypy cache not seeded"]
    # Only the record of its checkout: nothing copied, and no staging directory beside it.
    assert sorted(path.name for path in target.iterdir()) == [ROOT_FILE]
    assert sorted(path.name for path in target.parent.iterdir()) == [CACHE_NAME]


def test_a_mypy_whose_cache_reader_changed_shape_leaves_no_seed_behind(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    common = tmp_path / "git"
    _file_cache(common)
    monkeypatch.setitem(sys.modules, "mypy.cache", types.ModuleType("mypy.cache"))  # imports, without CacheMeta
    target = common / "worktrees" / "new" / CACHE_NAME

    assert seed(target, "/here", common) is None

    assert capsys.readouterr().out.startswith("Mypy cache seeding stopped: ImportError: ")
    assert not target.exists()
    assert list(target.parent.iterdir()) == []

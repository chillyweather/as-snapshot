"""Give a checkout's Mypy cache a start from another worktree's (#1341).

``./scripts/check`` keeps one Mypy cache per checkout, in the checkout's own
Git directory, and runs Mypy on the package by its absolute path. A fresh
worktree has no cache, and checking the package from nothing takes about a
minute, so before the first run its cache is seeded with a copy of the cache
another worktree of the clone wrote last.

Why a copy has to be made untrusted. Mypy 1.20 reuses a module's entry without
reading the source when the recorded path, size and modification time (whole
seconds) match the file; only when the path or the time differs does it
compare the source's hash (``validate_meta`` in ``mypy/build.py``), and it
drops the entry when the hash differs. Two checkouts can hold different text
of one module with the same size and second. Shown with one cache under
relative paths: check ``x: int = 111`` in one checkout, then ``x: int = "1"``
(same size, same modification second) in another, and the second run passes.
A copied cache can also hold an entry that names this checkout's own path: a
worktree seeded from this one, then run without one of its modules, keeps
that module's entry as it was, and seeding this checkout back from it later
hands Mypy an entry it trusts for whatever text the file now has.

So the copy is rewritten before it is used: every module entry in it records
a source path that no file has (``UNTRUSTED_PATH``), and an entry Mypy's
reader in this environment cannot read is dropped. Mypy then compares the
hash of every copied entry before it uses it, whatever checkout the entry came
from, keeps an entry only for text it has seen, and records the real path.
Later runs in this checkout trust their own entries as Mypy always does.

A cache records the checkout it was written for in ``autoscout-root``. A cache
written for this checkout's own path (an earlier worktree at the same place)
is not a seed either.

Seeding is only a speed-up. When it fails the cache starts empty. It also
gives up, and the cache starts empty, when copying takes longer than
``SEED_SECONDS``: a Mypy run in another worktree can hold that worktree's
database under an exclusive lock, and SQLite's backup waits for such a lock
without end. Mypy's cache reader is private (``librt.internal``,
``mypy.cache``) and may move in a Mypy upgrade, so it is imported only when
seeding, and a seed it cannot read starts the cache empty too.

The copy and its rewrite happen in a staging directory beside the cache,
which is renamed into place whole, so the cache directory either does not
exist or holds a whole rewritten seed, whatever stops the seeding.

    python -m autoscout.mypy_cache <cache dir> <checkout root> <Git common dir>
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

CACHE_NAME = "autoscout-mypy-cache"
ROOT_FILE = "autoscout-root"
# A source path no file can have: a path never holds a NUL byte.
UNTRUSTED_PATH = "\0autoscout-seeded"
META_SUFFIXES = (".meta.ff", ".meta.json")
# How long seeding may take in all. A cache of this project (about 13 MB) is
# copied in well under a second, and a Mypy run holds its database's lock only
# while it writes its results, so three seconds wait out a lock that is about
# to go; a cold Mypy run takes about a minute, so waiting longer for a seed
# saves nothing worth the risk of waiting on another worktree's run.
SEED_SECONDS = 3.0
# How often a copy that finds its source locked tries again.
_RETRY_SECONDS = 0.05


def _copier(deadline: float) -> Callable[[str, str], None]:
    """``_copy`` that raises ``TimeoutError`` once ``time.monotonic()`` passes ``deadline``."""

    def copy(source: str, destination: str) -> None:
        if time.monotonic() > deadline:
            raise TimeoutError("seeding took longer than its deadline")
        _copy(source, destination, deadline)

    return copy


def _written_at(cache: Path) -> float:
    """When anything in ``cache`` was last written."""
    return max((entry.stat().st_mtime for entry in cache.rglob("*") if entry.is_file()), default=0.0)


def _written_for(cache: Path) -> str | None:
    try:
        return (cache / ROOT_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def seed_candidates(common_dir: Path, target: Path, root: str) -> list[Path]:
    """The clone's other Mypy caches that may seed ``target``, last written first."""
    found = [common_dir / CACHE_NAME, *sorted((common_dir / "worktrees").glob(f"*/{CACHE_NAME}"))]
    candidates = [
        cache
        for cache in found
        if cache.is_dir() and cache.resolve() != target.resolve() and _written_for(cache) != root
    ]
    return sorted(candidates, key=_written_at, reverse=True)


def _copy(source: str, destination: str, deadline: float) -> None:
    """Copy one cache file; a SQLite database through SQLite, so a cache being written is read whole.

    A database whose copy has not finished by ``deadline`` raises ``TimeoutError``.
    """
    if source.endswith(".db"):

        def give_up_after_deadline(status: int, remaining: int, total: int) -> None:
            if time.monotonic() > deadline:
                raise TimeoutError(f"{source} stayed locked")

        # No busy timeout: a locked source returns at once, and the backup's
        # progress callback, called after every try, ends it at the deadline.
        reader = sqlite3.connect(Path(source).resolve().as_uri() + "?mode=ro", uri=True, timeout=0)
        try:
            writer = sqlite3.connect(destination)
            try:
                reader.backup(writer, pages=1024, progress=give_up_after_deadline, sleep=_RETRY_SECONDS)
            finally:
                writer.close()
        finally:
            reader.close()
        return
    if source.endswith((".db-wal", ".db-shm", ".db-journal")):
        return
    shutil.copy2(source, destination)


def _untrusted(name: str, data: bytes) -> bytes | None:
    """The module entry ``data`` recording ``UNTRUSTED_PATH``; ``None`` when Mypy here cannot read it."""
    # Private to Mypy: imported here, after seed has checked that they import.
    from librt.internal import ReadBuffer
    from librt.internal import WriteBuffer
    from librt.internal import cache_version
    from mypy.cache import CACHE_VERSION
    from mypy.cache import CacheMeta

    if name.endswith(".meta.json"):
        try:
            meta = json.loads(data)
        except ValueError:
            return None
        if not isinstance(meta, dict) or "path" not in meta:
            return None
        meta["path"] = UNTRUSTED_PATH
        return json.dumps(meta).encode("utf-8")
    header = bytes([cache_version(), CACHE_VERSION])
    if not data.startswith(header):
        return None
    entry = CacheMeta.read(ReadBuffer(data[len(header) :]), data_file="")
    if entry is None:
        return None
    entry.path = UNTRUSTED_PATH
    buffer = WriteBuffer()
    entry.write(buffer)
    return header + buffer.getvalue()


def _is_module_entry(name: str) -> bool:
    # A name starting with @ is Mypy's own bookkeeping (the fine-grained dependencies), not a module's entry.
    return name.endswith(META_SUFFIXES) and not os.path.basename(name).startswith("@")


def untrust(cache: Path) -> None:
    """Make Mypy compare the source hash of every module entry in ``cache`` before it uses it."""
    for database in cache.rglob("cache.db"):
        with closing(sqlite3.connect(database)) as connection, connection:
            for name, data in connection.execute("SELECT path, data FROM files2").fetchall():
                if not _is_module_entry(name):
                    continue
                rewritten = _untrusted(name, data) if isinstance(data, bytes) else None
                if rewritten is None:
                    connection.execute("DELETE FROM files2 WHERE path = ?", (name,))
                else:
                    connection.execute("UPDATE files2 SET data = ? WHERE path = ?", (rewritten, name))
    # A cache kept as files (Mypy's --no-sqlite-cache).
    for entry in [*cache.rglob("*.meta.ff"), *cache.rglob("*.meta.json")]:
        if not _is_module_entry(entry.name):
            continue
        rewritten = _untrusted(entry.name, entry.read_bytes())
        if rewritten is None:
            entry.unlink()
        else:
            entry.write_bytes(rewritten)


def seed(target: Path, root: str, common_dir: Path, seconds: float = SEED_SECONDS) -> Path | None:
    """Seed ``target`` from the clone's last-written other cache, when ``target`` does not exist yet.

    Gives up after ``seconds``. Returns the cache it was seeded from, or ``None``.
    """
    if target.exists():
        return None
    try:
        import librt.internal  # noqa: F401
        import mypy.cache  # noqa: F401
    except ImportError as error:
        print(f"Mypy's cache reader did not import: {error}")
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + seconds
    copy = _copier(deadline)
    for source in seed_candidates(common_dir, target, root):
        staging = Path(tempfile.mkdtemp(prefix=f".{CACHE_NAME}-", dir=target.parent))
        try:
            shutil.rmtree(staging)
            shutil.copytree(source, staging, copy_function=copy)
            untrust(staging)
            (staging / ROOT_FILE).write_text(root + "\n", encoding="utf-8")
            os.rename(staging, target)
            return source
        except (OSError, sqlite3.Error):
            # Past the deadline no other candidate is tried: the cache starts
            # empty. (copytree reports a copy's TimeoutError inside its own
            # shutil.Error, so the clock is read rather than the error.)
            if target.exists() or time.monotonic() > deadline:
                return None
        # A Mypy whose cache reader changed shape: seeding is only a speed-up.
        except Exception as error:
            print(f"Mypy cache seeding stopped: {type(error).__name__}: {error}")
            return None
        finally:
            # After the rename there is nothing left here to remove.
            shutil.rmtree(staging, ignore_errors=True)
    return None


def claim(target: Path, root: str) -> None:
    """Record that ``target`` is written for the checkout at ``root``."""
    target.mkdir(parents=True, exist_ok=True)
    (target / ROOT_FILE).write_text(root + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("cache", type=Path, help="this checkout's Mypy cache directory")
    parser.add_argument("root", help="this checkout's root, as Mypy is given it")
    parser.add_argument("common_dir", type=Path, help="the clone's common Git directory")
    args = parser.parse_args(argv)
    source = seed(args.cache, args.root, args.common_dir)
    claim(args.cache, args.root)
    print(f"Mypy cache seeded from {source}" if source else "Mypy cache not seeded")
    return 0


if __name__ == "__main__":
    sys.exit(main())

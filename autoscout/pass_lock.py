"""One pass at a time: the operating system's lock on a file, held for a whole pass (#1057, #1320).

The Kirkus pass and the Amazon list pass both take it. The lock is the
kernel's ``flock`` on the file, never the file itself: the file is created
once and never removed, and the lock goes with the descriptor, so a pass that
dies releases it and no stale lock is left. The lock file is opened without
following a symbolic link (#1320): a link named like the lock could
otherwise lead the pass to truncate whatever file it points to.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def pass_lock_held(lock: Path) -> bool:
    """Whether a live pass holds *lock*: an advisory probe of the same OS lock :func:`hold_pass_lock` takes.

    The probe tries the lock without waiting and lets it go at once, so it
    never holds a pass back; the pass takes the lock for real and closes
    any gap between this check and the start. An unopenable lock counts as
    held, so a check never starts a pass it cannot exclude.
    """
    try:
        descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


@contextmanager
def hold_pass_lock(lock: Path) -> Iterator[bool]:
    """Hold the pass lock for the whole pass; yields whether it was acquired.

    The PID written into the file is a diagnostic only. A lock that is a
    symbolic link is refused with :class:`OSError` before anything is written.
    """
    lock.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            acquired = False
        else:
            acquired = True
            os.ftruncate(descriptor, 0)
            os.write(descriptor, str(os.getpid()).encode("utf-8"))
        yield acquired
    finally:
        os.close(descriptor)

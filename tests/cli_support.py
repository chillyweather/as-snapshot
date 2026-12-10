"""Run the AutoScout command line in the test process (#1341).

Starting ``python -m autoscout`` costs about half a second of interpreter
start and package import before the command does anything, and the suite
started hundreds of them. ``run_cli`` calls ``autoscout.__main__.main``
instead and returns what ``subprocess.run(..., capture_output=True,
text=True)`` would: the exit status, and stdout and stderr as text.

A test whose subject is the process itself (the ``python -m`` entry, the
console script, a fresh interpreter, a second process, a signal, an exit
status the interpreter produces) still starts a real process.
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import traceback
from collections.abc import Callable
from collections.abc import Mapping
from pathlib import Path

from autoscout import __main__ as entry

# The argument list of ``python -m autoscout``: the module's file, then the arguments.
_ENTRY_ARGV0 = str(Path(entry.__file__).resolve())


def run_cli(
    *args: str,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    input: str | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run ``autoscout *args`` in this process as ``python -m autoscout`` would run in a child.

    *cwd*, *env*, *input* and *check* mean what they mean to ``subprocess.run``. The
    working directory, ``os.environ``, ``sys.argv`` and the standard streams
    are put back afterwards, whatever the command did.
    """
    arguments = [str(argument) for argument in args]
    saved_cwd = os.getcwd()
    saved_environ = dict(os.environ)
    saved_argv = sys.argv
    saved_streams = (sys.stdin, sys.stdout, sys.stderr)
    stdout = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    stderr = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="backslashreplace")
    try:
        if env is not None:
            os.environ.clear()
            os.environ.update(env)
        # A child's stdout is a pipe, so argparse wraps its help at the
        # 80-column fallback unless COLUMNS says otherwise. In this process
        # it would measure the developer's terminal instead.
        os.environ.setdefault("COLUMNS", "80")
        if cwd is not None:
            os.chdir(cwd)
        sys.argv = [_ENTRY_ARGV0, *arguments]
        sys.stdin = io.TextIOWrapper(io.BytesIO((input or "").encode("utf-8")), encoding="utf-8")
        sys.stdout, sys.stderr = stdout, stderr
        returncode = _exit_status(entry.main, arguments, stderr)
    finally:
        sys.stdin, sys.stdout, sys.stderr = saved_streams
        sys.argv = saved_argv
        os.chdir(saved_cwd)
        os.environ.clear()
        os.environ.update(saved_environ)
    command = [sys.executable, "-m", "autoscout", *arguments]
    completed = subprocess.CompletedProcess(command, returncode, _text(stdout), _text(stderr))
    if check:
        completed.check_returncode()
    return completed


def _exit_status(main: Callable[[list[str]], object], arguments: list[str], stderr: io.TextIOBase) -> int:
    """The status ``sys.exit(main())`` gives the process, with the interpreter's report of an uncaught error."""
    try:
        code = main(arguments)
    except SystemExit as exit_:
        code = exit_.code
    except Exception as error:
        traceback.print_exception(error, file=stderr)
        return 1
    if code is None:
        return 0
    if isinstance(code, int):
        return code & 0xFF
    print(code, file=stderr)
    return 1


def _text(stream: io.TextIOWrapper) -> str:
    """What ``text=True`` reads from a child's stream: UTF-8 with universal newlines."""
    stream.flush()
    raw = stream.buffer
    assert isinstance(raw, io.BytesIO)
    return raw.getvalue().decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")

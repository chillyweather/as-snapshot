"""What the tests of a recorded Run Tape share (#1364).

A night with ``"run_tape": {"record": true}`` asks for a web tape, which
needs VCR.py, the ``tape`` extra (ADR 0027). Without the library the night
runs untaped, so every test that needs a whole tape is marked
:data:`needs_vcr` and is skipped where the extra is not installed. A test
that does not need the library keeps running without it.
"""

from __future__ import annotations

import pytest

from autoscout import web_tape

needs_vcr = pytest.mark.skipif(
    not web_tape.library_available(), reason="VCR.py, the tape extra, is not installed (pip install -e '.[tape]')"
)

__all__ = ["needs_vcr"]

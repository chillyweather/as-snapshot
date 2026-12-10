"""A real ``BoundedHTTPFetcher`` over a test's own transport, without host spacing (#1341, #1392).

The spacing between requests to one host is the Web Door's (#1392), and a
test's own transport does not go through the door, so a test about what the
stage does with the pages it gets waits for nothing.
"""

from __future__ import annotations

from typing import Any

from autoscout.grounded_description import BoundedHTTPFetcher


def fetcher_on_virtual_clock(transport: Any) -> BoundedHTTPFetcher:
    """The real bounded fetcher over *transport*; the fetcher keeps no host spacing of its own."""
    return BoundedHTTPFetcher(transport=transport)

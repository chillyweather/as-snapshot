"""The Amazon list pass's page fetch over a fake Web Door transport, for tests (#1390).

The page-fetch function opens its request with the Web Door admission the
pass holds for the URL; the door's transport is the one seam. A test that
answered the fetch's requests with an injected opener now answers them with
the same opener through :func:`door_fetcher`: the opener becomes the door's
transport, and the handlers each request was sent with are recorded. Called
outside a pass, the fetch is called inside an admission of its own, as the
pass would call it.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from typing import Any

import pytest

from autoscout import web_door
from autoscout.amazon_list_pass import Fetch
from autoscout.amazon_list_pass import PassSettings
from autoscout.amazon_list_pass import page_fetcher

# An opener as the fetch took one: the request, and its timeout by name.
Opener = Callable[..., Any]


def answer_with(monkeypatch: pytest.MonkeyPatch, opener: Opener) -> list[tuple[Any, ...]]:
    """Make *opener* the Web Door's transport; returns the handlers each request reached it with, in order."""
    handlers_sent: list[tuple[Any, ...]] = []

    def transport(request: Any, timeout: float, handlers: tuple[Any, ...] = ()) -> Any:
        handlers_sent.append(tuple(handlers))
        return opener(request, timeout=timeout)

    monkeypatch.setattr(web_door, "transport", transport)
    return handlers_sent


def admitted(fetch: Fetch) -> Fetch:
    """*fetch*, called inside a Web Door admission for its URL unless the caller already holds one."""

    def call(url: str, allowance_seconds: float | None = None) -> Mapping[str, Any]:
        if web_door.admission_for(url) is not None:
            return _call(fetch, url, allowance_seconds)
        with web_door.admit(url, owner=object(), wait=lambda _seconds: None):
            return _call(fetch, url, allowance_seconds)

    return call


def _call(fetch: Fetch, url: str, allowance_seconds: float | None) -> Mapping[str, Any]:
    # The page-fetch function takes no allowance at all when the caller gives none.
    return fetch(url) if allowance_seconds is None else fetch(url, allowance_seconds)  # type: ignore[call-arg]


def door_fetcher(monkeypatch: pytest.MonkeyPatch, settings: PassSettings, opener: Opener) -> Fetch:
    """The real page-fetch function of *settings*, its requests answered by *opener* through the door's transport."""
    answer_with(monkeypatch, opener)
    return admitted(page_fetcher(settings))


__all__ = ["admitted", "answer_with", "door_fetcher"]

"""Fakes at the Web Door's one seam, ``web_door.transport`` (#1392, #1393).

Every page AutoScout reads goes through the Web Door: the enrichment transport
(``grounded_description.StandardLibraryHTTPTransport``), capture's bounded page
fetch, the collectors and the source probe. A test that wants the real code,
with its pacing, refusals and redirects, replaces only the door's transport.
:class:`DoorTransport` answers each request with a canned page and records what
reached it; :class:`DoorSeam`, the ``door_seam`` fixture of ``tests/conftest.py``,
is the one way a test installs a fake there, a door-shaped one or one shaped
like the ``urlopen`` the collectors package exposed before #1393.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from email.message import Message
from io import BytesIO
from typing import Any
from typing import TypeVar
from typing import cast
from urllib.error import HTTPError
from urllib.request import Request
from urllib.response import addinfourl

import pytest

from autoscout import web_door

HTML = "text/html; charset=utf-8"


def page_response(url: str, body: str | bytes, *, status: int = 200, content_type: str = HTML) -> addinfourl:
    """A urllib response for *url* holding *body*."""
    data = body.encode("utf-8") if isinstance(body, str) else body
    headers = Message()
    headers["Content-Type"] = content_type
    headers["Content-Length"] = str(len(data))
    response = addinfourl(BytesIO(data), headers, url, status)
    response.msg = "OK"
    return response


def redirect(url: str, location: str, *, status: int = 302) -> HTTPError:
    """The ``HTTPError`` a one-hop transport raises for a redirect from *url* to *location*."""
    headers = Message()
    headers["Location"] = location
    return HTTPError(url, status, "Found", headers, BytesIO(b""))


# What a request is answered with: a body, a redirect target (``Redirect``), or ``None`` for a 404.
class Redirect(str):
    """A page answered with a redirect to this URL."""


Answer = str | bytes | Redirect | None


class DoorTransport:
    """``web_door.transport`` answering each URL by its longest matching prefix in *pages*.

    ``requests`` holds every URL that reached it, redirect hops included,
    ``timeouts`` the socket timeout of each, and ``calls`` both. *on_request*
    is called with each URL as it arrives (a test moves its clock there).
    A URL no prefix matches gets *default*.
    """

    def __init__(
        self,
        pages: Mapping[str, Answer] | None = None,
        *,
        default: Answer = None,
        content_type: str = HTML,
        on_request: Callable[[str], None] | None = None,
    ) -> None:
        self.pages = dict(pages or {})
        self.default = default
        self.content_type = content_type
        self.on_request = on_request
        self.requests: list[str] = []
        self.timeouts: list[float] = []

    @property
    def calls(self) -> list[dict[str, Any]]:
        return [{"url": url, "timeout": timeout} for url, timeout in zip(self.requests, self.timeouts, strict=True)]

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        url = request.full_url
        self.requests.append(url)
        self.timeouts.append(timeout)
        if self.on_request is not None:
            self.on_request(url)
        matches = [prefix for prefix in self.pages if url.startswith(prefix)]
        answer = self.pages[max(matches, key=len)] if matches else self.default
        if answer is None:
            raise HTTPError(url, 404, "Not Found", Message(), BytesIO(b""))
        if isinstance(answer, Redirect):
            raise redirect(url, str(answer))
        return page_response(url, answer, content_type=self.content_type)


DoorT = TypeVar("DoorT", bound=DoorTransport)
FakeT = TypeVar("FakeT")


def install(monkeypatch: pytest.MonkeyPatch, door_transport: DoorT) -> DoorT:
    """Make *door_transport* the Web Door's transport for the test."""
    monkeypatch.setattr(web_door, "transport", door_transport)
    return door_transport


class DoorSeam:
    """The Web Door's transport for one test (the ``door_seam`` fixture); every fake reaches the door through it.

    :meth:`transport` installs a fake called as the door calls its transport,
    ``transport(request, timeout, handlers=...)``. :meth:`opener` installs a
    fake called as ``urlopen`` was, ``opener(request, timeout=...)``: the shape
    of the fakes written for the collectors package's ``urlopen`` and the
    probe's ``opener``, which the door's transport replaced (#1393). Either way
    the fake answers one hop: a redirect it raises as an ``HTTPError`` is
    followed, or not, by the door, under the caller's redirect rule.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch

    def transport(self, fake: FakeT) -> FakeT:
        """Make *fake*, called as the door's transport, the door's transport for the test."""
        self._monkeypatch.setattr(web_door, "transport", fake)
        return fake

    def opener(self, fake: FakeT) -> FakeT:
        """Make *fake*, called as ``urlopen(request, timeout=...)``, the door's transport for the test."""

        def transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
            del handlers
            return cast(Callable[..., Any], fake)(request, timeout=timeout)

        self._monkeypatch.setattr(web_door, "transport", transport)
        return fake


class StepClock:
    """An elapsed-time clock for ``elapsed_time.installed``: it moves only when slept on, and records each sleep."""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def utc_now(self) -> Any:
        from datetime import UTC
        from datetime import datetime

        return datetime(2026, 12, 8, tzinfo=UTC)

    def passed(self, label: str) -> None:
        del label


__all__ = ["HTML", "DoorSeam", "DoorTransport", "Redirect", "StepClock", "install", "page_response", "redirect"]

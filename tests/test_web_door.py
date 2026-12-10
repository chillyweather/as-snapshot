"""The Web Door: refusals, pacing by Host Policy entry, redirects, the cap and the admission (#1388).

The tests cross the door's interface only: a request goes in, a fake
transport records what was sent and when, and refusals are observed as the
exceptions the caller sees. The clock is a fake that the caller's own wait moves.
"""

from __future__ import annotations

import copy
import io
import pickle
import threading
import urllib.error
from collections.abc import Callable
from contextlib import ExitStack
from email.message import Message
from typing import Any
from urllib.request import BaseHandler
from urllib.request import HTTPCookieProcessor
from urllib.request import HTTPRedirectHandler
from urllib.request import OpenerDirector
from urllib.request import ProxyHandler
from urllib.request import Request

import pytest

from autoscout import host_pacing
from autoscout import web_door
from autoscout.host_policy import HostPolicy
from autoscout.host_policy import committed_policy
from autoscout.host_policy import parse_policy
from autoscout.web_door import FOLLOW_REDIRECTS
from autoscout.web_door import NO_REDIRECTS
from autoscout.web_door import CapUsedUp
from autoscout.web_door import HostHandoffError
from autoscout.web_door import HostRefused
from autoscout.web_door import LoopbackRedirectRefused
from autoscout.web_door import PathRefused
from autoscout.web_door import RedirectRefused
from autoscout.web_door import SchemeRefused
from autoscout.web_door import UrlRefused
from autoscout.web_door import WebDoor
from autoscout.web_door import WebDoorRefusal
from autoscout.web_door import WebDoorUsageError
from autoscout.web_door import bounded_redirects

SHOP_DELAY = 90.0
OPEN_DELAY = 5.0


def _policy() -> HostPolicy:
    return parse_policy(
        {
            "format_version": 1,
            "entries": [
                {
                    "id": "shop",
                    "labels": ["shop"],
                    "access": "allowed",
                    "min_delay_seconds": SHOP_DELAY,
                    "cap": {"requests": 2, "window_seconds": 600},
                    "basis": "the shop's own terms",
                },
                {
                    "id": "open-site",
                    "hosts": ["open.example.test"],
                    "access": "allowed",
                    "min_delay_seconds": OPEN_DELAY,
                    "basis": "the open site's robots file",
                },
                {
                    "id": "paths",
                    "hosts": ["paths.example.test"],
                    "access": "allowed",
                    "allowed_paths": ["/", "/books/[0-9]+"],
                    "min_delay_seconds": 0,
                    "cap": {"requests": 3, "window_seconds": 600},
                    "basis": "a permission naming book pages only",
                },
                {
                    "id": "closed",
                    "domains": ["closed.example.test"],
                    "access": "refused",
                    "min_delay_seconds": 0,
                    "basis": "the closed site refuses automated readers",
                },
            ],
        }
    )


class _Clock:
    """A fake monotonic clock; the caller's wait moves it and is recorded."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def wait(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


class _Response(io.BytesIO):
    def __init__(self, url: str) -> None:
        super().__init__(b"ok")
        self.url = url


def _redirect(url: str, location: str, code: int = 302) -> urllib.error.HTTPError:
    headers = Message()
    headers["Location"] = location
    return urllib.error.HTTPError(url, code, "Found", headers, io.BytesIO(b""))


class _Site:
    """The fake transport: records each request (time, method, URL) and answers from *answers*."""

    def __init__(self, clock: _Clock, answers: dict[str, Any] | None = None) -> None:
        self.clock = clock
        self.answers = answers or {}
        self.sent: list[tuple[float, str, str]] = []

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        self.sent.append((self.clock.now, request.get_method(), request.full_url))
        answer = self.answers.get(request.full_url)
        if isinstance(answer, BaseException):
            raise answer
        return _Response(request.full_url)

    @property
    def times(self) -> list[float]:
        return [sent for sent, _method, _url in self.sent]


def _unreachable(request: Request, timeout: float, handlers: Any = ()) -> Any:
    raise AssertionError(f"the transport was reached for {request.full_url}")


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(host_pacing, "clock", fake)
    return fake


@pytest.fixture
def site(clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> _Site:
    fake = _Site(clock)
    monkeypatch.setattr(web_door, "transport", fake)
    return fake


@pytest.fixture
def door() -> WebDoor:
    return WebDoor(_policy())


def _send(door: WebDoor, url: str, owner: object, wait: Callable[[float], None], delay: float = 0.0, **kw: Any) -> Any:
    return door.send(Request(url), owner=owner, wait=wait, timeout=5, delay_seconds=delay, **kw)


# ── Refusals before any connection ───────────────────────────────────────


@pytest.mark.parametrize("url", ["https://closed.example.test/a", "https://www.closed.example.test/b"])
def test_a_refused_host_raises_a_named_refusal_before_any_connection(
    url: str, door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(HostRefused) as refused:
        _send(door, url, object(), clock.wait)

    assert isinstance(refused.value, urllib.error.URLError)
    assert (refused.value.entry_id, refused.value.reason_code) == ("closed", "host_refused")
    assert refused.value.host == url.split("/")[2]
    assert "closed" in str(refused.value) and "the closed site refuses automated readers" in str(refused.value)
    assert clock.waits == []


def test_admit_and_lease_refuse_a_refused_host_before_their_body_runs(
    door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)
    ran: list[str] = []

    with pytest.raises(HostRefused):
        with door.admit("https://closed.example.test/", owner=object(), wait=clock.wait):
            ran.append("admit")
    with pytest.raises(HostRefused):
        with door.lease("https://closed.example.test/", 1, owner=object(), wait=clock.wait):
            ran.append("lease")

    assert ran == []


def test_a_path_outside_the_entrys_allowed_paths_is_refused_and_its_paths_are_open(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    owner = object()
    _send(door, "https://paths.example.test/books/42", owner, clock.wait)
    _send(door, "https://paths.example.test", owner, clock.wait)

    with pytest.raises(PathRefused) as refused:
        _send(door, "https://paths.example.test/search?q=x", owner, clock.wait)

    assert refused.value.reason_code == "path_not_allowed" and refused.value.entry_id == "paths"
    assert [url for _t, _m, url in site.sent] == ["https://paths.example.test/books/42", "https://paths.example.test"]


def test_a_refusal_is_handled_where_a_failed_fetch_is(door: WebDoor, clock: _Clock) -> None:
    try:
        _send(door, "https://closed.example.test/", object(), clock.wait)
    except urllib.error.URLError as failure:
        assert isinstance(failure, WebDoorRefusal)
    else:  # pragma: no cover - the refusal is the point
        raise AssertionError("not refused")


# ── The committed table ──────────────────────────────────────────────────

AMAZON_SITES = [
    "https://www.amazon.com/charts",
    "https://www.amazon.de/charts",
    "https://www.amazon.co.jp/gp/bestsellers/books",
    "https://us.amazon.com/x",
    "https://amazon.com.be/x",
    "https://WWW.AMAZON.CO.UK./x",
    "https://www.amazon.es:443/x",
]


def test_the_committed_host_policy_loads() -> None:
    assert committed_policy().entries


@pytest.mark.parametrize("url", AMAZON_SITES)
def test_every_amazon_national_site_resolves_to_one_entry(url: str) -> None:
    entry = committed_policy().entry_for_url(url)

    assert entry is not None and entry.id == "amazon"


@pytest.mark.parametrize("same_run", [False, True])
def test_two_amazon_sites_share_one_queue_spaced_by_the_tables_delay(
    same_run: bool, site: _Site, clock: _Clock
) -> None:
    door = WebDoor(committed_policy())
    first, second = object(), object()
    amazon = committed_policy().entry_for_url(AMAZON_SITES[0])
    assert amazon is not None
    amazon_delay = amazon.min_delay_seconds

    _send(door, "https://www.amazon.com/charts", first, clock.wait, delay=1)
    _send(door, "https://www.amazon.de/charts", first if same_run else second, clock.wait, delay=1)

    assert site.times[1] - site.times[0] == amazon_delay == 90


def test_apps_npr_org_is_allowed_while_www_npr_org_is_refused(site: _Site, clock: _Clock) -> None:
    door = WebDoor(committed_policy())

    _send(door, "https://apps.npr.org/best-books/2026.json", object(), clock.wait, delay=3)
    with pytest.raises(HostRefused) as refused:
        _send(door, "https://www.npr.org/books", object(), clock.wait)

    assert refused.value.entry_id == "npr-www"
    assert [url for _t, _m, url in site.sent] == ["https://apps.npr.org/best-books/2026.json"]


@pytest.mark.parametrize(
    ("url", "entry_id"),
    [
        ("https://www.aladin.co.kr/shop/wbrowse.aspx", "aladin"),
        ("https://ourhousebook.ru/catalog/", "ourhousebook"),
        ("https://www.publishersmarketplace.com/deals/", "publishers-marketplace"),
        ("https://www.todostuslibros.com/busquedas?keyword=x", "todostuslibros"),
        ("https://reader.publishersweekly.com/account/x", "pw-reader"),
    ],
)
def test_the_committed_door_refuses_the_tables_refused_hosts_and_paths(
    url: str, entry_id: str, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(HostRefused) as refused:
        web_door.send(Request(url), owner=object(), wait=clock.wait, timeout=5)

    assert refused.value.entry_id == entry_id


@pytest.mark.parametrize(
    "url",
    [
        "https://www.todostuslibros.com/",
        "https://www.todostuslibros.com/libros/libro_9788499428398",
        "https://reader.publishersweekly.com/publishers_weekly/20261130/index.html",
        "https://www.kirkusreviews.com/discover-books/nonfiction",
        "https://catalogo.bne.es/view/sru/34BNE_INST",
        "https://unknown.example.test/page",
    ],
)
def test_the_committed_door_allows_the_tables_allowed_hosts_and_unknown_hosts(
    url: str, site: _Site, clock: _Clock
) -> None:
    web_door.send(Request(url), owner=object(), wait=clock.wait, timeout=5)

    assert [sent_url for _t, _m, sent_url in site.sent] == [url]


# ── Redirects ────────────────────────────────────────────────────────────


def test_a_redirect_into_a_refused_host_is_refused(door: WebDoor, clock: _Clock) -> None:
    site = _Site(
        clock,
        {"https://open.example.test/a": _redirect("https://open.example.test/a", "https://closed.example.test/b")},
    )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(HostRefused) as refused:
            _send(door, "https://open.example.test/a", object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert refused.value.entry_id == "closed"
    assert [url for _t, _m, url in site.sent] == ["https://open.example.test/a"]


def test_a_redirect_to_a_path_the_entry_does_not_allow_is_refused(door: WebDoor, clock: _Clock) -> None:
    start = "https://paths.example.test/books/1"
    site = _Site(clock, {start: _redirect(start, "/login")})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(PathRefused):
            _send(door, start, object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert len(site.sent) == 1


def test_no_redirect_rule_surfaces_the_3xx_to_the_caller(door: WebDoor, clock: _Clock) -> None:
    start = "https://open.example.test/a"
    site = _Site(clock, {start: _redirect(start, "https://open.example.test/b")})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(urllib.error.HTTPError) as surfaced:
            _send(door, start, object(), clock.wait, redirects=NO_REDIRECTS)

    assert surfaced.value.code == 302
    assert [url for _t, _m, url in site.sent] == [start]


def test_a_bounded_rule_stops_at_its_hop_count_and_a_hop_waits_only_inside_its_entry(
    door: WebDoor, clock: _Clock
) -> None:
    chain = {
        "https://open.example.test/1": _redirect("https://open.example.test/1", "/2"),
        "https://open.example.test/2": _redirect("https://open.example.test/2", "https://unknown.example.test/3"),
        "https://unknown.example.test/3": _redirect("https://unknown.example.test/3", "https://open.example.test/4"),
    }
    site = _Site(clock, chain)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(urllib.error.HTTPError) as stopped:
            _send(door, "https://open.example.test/1", object(), clock.wait, delay=30, redirects=bounded_redirects(2))
        followed = _send(door, "https://open.example.test/2", object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert stopped.value.code == 302
    assert [url for _t, _m, url in site.sent[:3]] == list(chain)
    # The hop inside the entry waits the declared 30 s; the hop to the unknown host adds no wait (#1421).
    assert site.times[:3] == [1000.0, 1030.0, 1030.0]
    assert followed.url == "https://open.example.test/4"


def test_a_followed_303_after_a_post_is_a_get_as_urllib_makes_it(door: WebDoor, clock: _Clock) -> None:
    start = "https://open.example.test/form"
    site = _Site(clock, {start: _redirect(start, "/done", code=303)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        door.send(Request(start, data=b"x=1"), owner=object(), wait=clock.wait, timeout=5, redirects=FOLLOW_REDIRECTS)

    assert [(method, url) for _t, method, url in site.sent] == [
        ("POST", start),
        ("GET", "https://open.example.test/done"),
    ]


# ── Pacing ───────────────────────────────────────────────────────────────


def test_an_unknown_host_is_allowed_with_its_callers_delay_as_host_pacing_paces_it(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    """The #1316 scenario, through the door: an unknown host behaves as host_pacing does today."""
    host = "https://unknown.example.test"
    kirkus, best_of = object(), object()

    _send(door, f"{host}/a", kirkus, clock.wait, delay=20)
    clock.now += 6
    _send(door, f"{host}/b", best_of, clock.wait, delay=10)
    clock.now += 10  # the run's own pause, which it waits itself
    _send(door, f"{host}/c", best_of, clock.wait, delay=10)
    _send(door, f"{host}/d", kirkus, clock.wait, delay=20)
    _send(door, "https://other.example.test/e", kirkus, clock.wait, delay=20)

    assert clock.waits == [14.0, 20.0]


def test_an_unknown_host_shares_its_queue_with_host_pacing(door: WebDoor, site: _Site, clock: _Clock) -> None:
    with host_pacing.paced_request("https://unknown.example.test/a", 10, owner=object(), wait=clock.wait):
        pass

    _send(door, "https://unknown.example.test/b", object(), clock.wait, delay=10)

    assert clock.waits == [10.0]


def test_loopback_is_exempt_from_policy_and_pacing(door: WebDoor, site: _Site, clock: _Clock) -> None:
    owner = object()
    for url in ["http://127.0.0.1:8080/a", "http://127.0.0.1:8080/b", "http://localhost/c", "http://[::1]/d"]:
        _send(door, url, object(), clock.wait, delay=60)
        _send(door, url, owner, clock.wait, delay=60)

    assert clock.waits == [] and len(site.sent) == 8


@pytest.mark.parametrize(("declared", "expected"), [(2.0, OPEN_DELAY), (8.0, 8.0)])
def test_the_wait_is_the_larger_of_the_tables_delay_and_the_declared_one(
    declared: float, expected: float, door: WebDoor, site: _Site, clock: _Clock
) -> None:
    _send(door, "https://open.example.test/a", object(), clock.wait, delay=declared)
    _send(door, "https://open.example.test/b", object(), clock.wait, delay=declared)

    assert clock.waits == [expected]
    assert site.times[1] - site.times[0] == expected


def test_the_tables_delay_holds_between_two_requests_of_the_same_run(door: WebDoor, site: _Site, clock: _Clock) -> None:
    owner = object()
    _send(door, "https://open.example.test/a", owner, clock.wait, delay=1)
    clock.now += 1  # the run's own pause
    _send(door, "https://open.example.test/b", owner, clock.wait, delay=1)

    assert clock.waits == [OPEN_DELAY - 1]


def test_a_wait_that_raises_sends_nothing(door: WebDoor, site: _Site, clock: _Clock) -> None:
    _send(door, "https://open.example.test/a", object(), clock.wait)

    def refuse(_seconds: float) -> None:
        raise TimeoutError("past the deadline")

    with pytest.raises(TimeoutError):
        _send(door, "https://open.example.test/b", object(), refuse)

    assert [url for _t, _m, url in site.sent] == ["https://open.example.test/a"]


def test_a_request_that_raises_still_counts(door: WebDoor, clock: _Clock) -> None:
    site = _Site(clock, {"https://open.example.test/a": urllib.error.URLError("reset")})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(urllib.error.URLError):
            _send(door, "https://open.example.test/a", object(), clock.wait)
        _send(door, "https://open.example.test/b", object(), clock.wait)

    assert clock.waits == [OPEN_DELAY]


# ── The lease ────────────────────────────────────────────────────────────


def test_a_lease_holds_the_host_against_other_runs_and_keeps_its_own_pause(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    run, other = object(), object()
    polls: list[float] = []
    other_sent = threading.Event()

    def other_wait(seconds: float) -> None:
        polls.append(seconds)
        threading.Event().wait(0.001)

    def other_request() -> None:
        _send(door, "https://open.example.test/other", other, other_wait, delay=1)
        other_sent.set()

    with door.lease("https://open.example.test/", 10, owner=run, wait=clock.wait):
        _send(door, "https://open.example.test/1", run, clock.wait, delay=10)
        worker = threading.Thread(target=other_request)
        worker.start()
        clock.now += 10  # the run's own pause
        _send(door, "https://open.example.test/2", run, clock.wait, delay=10)
        assert not other_sent.wait(0.05)
    worker.join(timeout=10)

    assert [url for _t, _m, url in site.sent] == [
        "https://open.example.test/1",
        "https://open.example.test/2",
        "https://open.example.test/other",
    ]
    assert polls and set(polls[:-1]) == {host_pacing.HOST_POLL_SECONDS}
    assert polls[-1] == 10.0  # the larger declared delay after the run's last request


def test_a_lease_whose_handoff_cannot_be_kept_raises_host_handoff_error(door: WebDoor, clock: _Clock) -> None:
    ran: list[str] = []
    with ExitStack() as held:
        held.enter_context(door.admit("https://open.example.test/a", 10, owner=object(), wait=clock.wait))
        with pytest.raises(HostHandoffError):
            with door.lease(
                "https://open.example.test/", 10, owner=object(), wait=clock.wait, request_allowance_seconds=5
            ):
                ran.append("body")

    assert ran == []
    assert sum(clock.waits) <= 5 + 10


# ── The cap ──────────────────────────────────────────────────────────────


def test_the_cap_refuses_after_the_last_allowed_request_and_allows_again_after_the_window(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    owner = object()
    _send(door, "https://www.shop.test/1", owner, clock.wait)
    _send(door, "https://eu.shop.test/2", owner, clock.wait)
    waited = list(clock.waits)

    with pytest.raises(CapUsedUp) as used_up:
        _send(door, "https://www.shop.test/3", owner, clock.wait)

    assert (used_up.value.entry_id, used_up.value.reason_code) == ("shop", "cap_used_up")
    assert clock.waits == waited  # refused without waiting
    clock.now = site.times[0] + 600
    _send(door, "https://www.shop.test/4", owner, clock.wait)
    assert [url for _t, _m, url in site.sent][-1] == "https://www.shop.test/4"


# ── The admission ────────────────────────────────────────────────────────


def test_admit_refuses_before_its_body_and_a_capped_admit_does_not_wait(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    for number in (1, 2):
        _send(door, f"https://www.shop.test/{number}", object(), clock.wait)
    waits = list(clock.waits)
    ran: list[str] = []

    with pytest.raises(CapUsedUp):
        with door.admit("https://www.shop.test/3", owner=object(), wait=clock.wait):
            ran.append("body")

    assert ran == [] and clock.waits == waits


def test_an_admission_opens_from_a_worker_thread(door: WebDoor, site: _Site, clock: _Clock) -> None:
    answers: list[Any] = []

    with door.admit("https://open.example.test/a", owner=object(), wait=clock.wait) as admission:
        worker = threading.Thread(
            target=lambda: answers.append(admission.open(Request("https://open.example.test/a"), timeout=5))
        )
        worker.start()
        worker.join(timeout=10)

    assert [response.url for response in answers] == ["https://open.example.test/a"]


def test_an_admission_opens_one_request_and_only_to_its_own_host(door: WebDoor, site: _Site, clock: _Clock) -> None:
    with door.admit("https://open.example.test/a", owner=object(), wait=clock.wait) as admission:
        with pytest.raises(WebDoorUsageError):
            admission.open(Request("https://unknown.example.test/a"), timeout=5)
        admission.open(Request("https://open.example.test/a"), timeout=5)
        with pytest.raises(WebDoorUsageError):
            admission.open(Request("https://open.example.test/a"), timeout=5)
    with pytest.raises(WebDoorUsageError):
        admission.open(Request("https://open.example.test/a"), timeout=5)

    assert len(site.sent) == 1


def test_an_amazon_admission_opens_any_amazon_site(site: _Site, clock: _Clock) -> None:
    door = WebDoor(committed_policy())

    with door.admit("https://www.amazon.com/charts", owner=object(), wait=clock.wait) as admission:
        admission.open(Request("https://www.amazon.de/charts"), timeout=5)

    assert [url for _t, _m, url in site.sent] == ["https://www.amazon.de/charts"]


def test_an_admitted_request_finishes_when_the_body_ends(door: WebDoor, site: _Site, clock: _Clock) -> None:
    with door.admit("https://open.example.test/a", owner=object(), wait=clock.wait) as admission:
        admission.open(Request("https://open.example.test/a"), timeout=5)
        clock.now += 30  # the caller reads the body for half a minute
    finished = clock.now

    _send(door, "https://open.example.test/b", object(), clock.wait, delay=1)

    assert site.times[1] == finished + OPEN_DELAY


def test_an_admission_never_opened_is_fine_and_still_spaces_the_next(door: WebDoor, site: _Site, clock: _Clock) -> None:
    with door.admit("https://open.example.test/a", owner=object(), wait=clock.wait):
        pass

    _send(door, "https://open.example.test/b", object(), clock.wait)

    assert clock.waits == [OPEN_DELAY] and len(site.sent) == 1


# ── Review fixes (#1388) ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "entry_id"),
    [
        ("https://www.npr%2Eorg/books", "npr-www"),
        ("https://www.aladin%2Eco.kr/x", "aladin"),
        ("https://www.n\u00adpr.org/books", "npr-www"),
        ("https://WWW.NPR.ORG./books", "npr-www"),
        ("https://npr.org/books", "npr-www"),
        ("https://www.todostuslibros%2Ecom/busquedas", "todostuslibros"),
        ("https://todostuslibros.com/busquedas", "todostuslibros"),
    ],
)
def test_the_door_reads_the_host_the_connection_will_reach(
    url: str, entry_id: str, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(HostRefused) as refused:
        web_door.send(Request(url), owner=object(), wait=clock.wait, timeout=5)

    assert refused.value.entry_id == entry_id


def test_the_bare_todostuslibros_domain_keeps_the_entrys_paths(site: _Site, clock: _Clock) -> None:
    web_door.send(
        Request("https://todostuslibros.com/libros/libro_9788499428398"), owner=object(), wait=clock.wait, timeout=5
    )

    assert len(site.sent) == 1


def test_an_encoded_host_keeps_its_entrys_delay_and_cap(door: WebDoor, site: _Site, clock: _Clock) -> None:
    _send(door, "https://www.shop.test/1", object(), clock.wait)
    _send(door, "https://www%2Eshop.test/2", object(), clock.wait)

    with pytest.raises(CapUsedUp):
        _send(door, "https://www.SHOP%2etest/3", object(), clock.wait)
    assert clock.waits == [SHOP_DELAY]


@pytest.mark.parametrize(
    "url",
    [
        "http://evil.example\\@127.0.0.1/",
        "https://user@www.example.test/",
        "https:///x",
        "https://a b.test/",
        "https://www%252Enpr.org/",
        "https://www..example.test/",
        "https://www.example.test:http/",
        "https://[::zz]/",
    ],
)
def test_a_url_whose_host_the_door_cannot_read_is_refused_by_name(
    url: str, door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(UrlRefused) as refused:
        with door.admit(url, owner=object(), wait=clock.wait):
            raise AssertionError("admitted")

    assert isinstance(refused.value, urllib.error.URLError)
    assert (refused.value.entry_id, refused.value.reason_code) == (None, "url_unreadable")


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://ftp.example.test/x", "data:text/plain,x"])
def test_only_http_and_https_are_sent(url: str, door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(SchemeRefused) as refused:
        _send(door, url, object(), clock.wait)

    assert refused.value.reason_code == "scheme_not_allowed"


@pytest.mark.parametrize(
    ("location", "refusal"),
    [
        ("ftp://ftp.example.test/x", SchemeRefused),
        ("file:///etc/passwd", SchemeRefused),
        ("https://closed%2Eexample.test/x", HostRefused),
        ("http://evil.example\\@127.0.0.1/", UrlRefused),
        ("https://[::zz]/", UrlRefused),
    ],
)
def test_every_hop_is_read_as_its_connection_would_read_it(
    location: str, refusal: type[WebDoorRefusal], door: WebDoor, clock: _Clock
) -> None:
    start = "https://unknown.example.test/a"
    site = _Site(clock, {start: _redirect(start, location)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(refusal):
            _send(door, start, object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert len(site.sent) == 1


def _slow_poll(clock: _Clock, polls: list[float]) -> Callable[[float], None]:
    """A wait whose polls take real time but no virtual time, so another thread can finish."""

    def wait(seconds: float) -> None:
        if seconds == host_pacing.HOST_POLL_SECONDS:
            polls.append(seconds)
            threading.Event().wait(0.001)
            return
        clock.wait(seconds)

    return wait


def test_one_request_to_an_entry_at_a_time_even_from_one_owners_two_threads(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    owner, polls = object(), []
    first_in, release = threading.Event(), threading.Event()

    def first() -> None:
        with door.admit("https://open.example.test/1", owner=owner, wait=clock.wait) as admission:
            admission.open(Request("https://open.example.test/1"), timeout=5)
            first_in.set()
            release.wait(10)

    worker = threading.Thread(target=first)
    worker.start()
    assert first_in.wait(10)
    second = threading.Thread(
        target=lambda: _send(door, "https://open.example.test/2", owner, _slow_poll(clock, polls), delay=1)
    )
    second.start()
    threading.Event().wait(0.05)
    assert len(site.sent) == 1 and polls
    clock.now += 2  # the first request is read for two seconds
    finished = clock.now
    release.set()
    worker.join(10)
    second.join(10)

    assert site.times[1] == finished + OPEN_DELAY


def test_an_admit_inside_an_admit_for_the_same_entry_is_a_usage_error(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    owner = object()
    with door.admit("https://www.shop.test/1", owner=owner, wait=clock.wait):
        with pytest.raises(WebDoorUsageError):
            with door.admit("https://eu.shop.test/2", owner=owner, wait=clock.wait):
                pass
        # An unknown host keeps today's re-entrant pacing.
        with door.admit("https://unknown.example.test/a", owner=owner, wait=clock.wait):
            with door.admit("https://unknown.example.test/b", owner=owner, wait=clock.wait):
                pass

    assert site.sent == []


def test_an_admission_never_opened_or_refused_spends_no_cap(door: WebDoor, site: _Site, clock: _Clock) -> None:
    for _ in range(3):
        with door.admit("https://www.shop.test/1", owner=object(), wait=clock.wait):
            pass
    for _ in range(2):
        with door.admit("https://paths.example.test/books/1", owner=object(), wait=clock.wait) as admission:
            with pytest.raises(PathRefused):
                admission.open(Request("https://paths.example.test/search"), timeout=5)

    _send(door, "https://www.shop.test/2", object(), clock.wait)
    _send(door, "https://www.shop.test/3", object(), clock.wait)
    for number in range(3):
        _send(door, f"https://paths.example.test/books/{number}", object(), clock.wait)

    assert len(site.sent) == 5


def test_a_redirect_hop_inside_the_entry_counts_in_its_cap(door: WebDoor, clock: _Clock) -> None:
    start = "https://www.shop.test/old"
    site = _Site(clock, {start: _redirect(start, "https://eu.shop.test/new")})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        _send(door, start, object(), clock.wait, redirects=FOLLOW_REDIRECTS)
        with pytest.raises(CapUsedUp):
            _send(door, "https://www.shop.test/other", object(), clock.wait)

    assert len(site.sent) == 2


def test_a_redirect_loop_in_a_capped_entry_is_stopped_by_the_cap(door: WebDoor, clock: _Clock) -> None:
    loop = "https://www.shop.test/loop"
    site = _Site(clock, {loop: _redirect(loop, loop)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(CapUsedUp):
            _send(door, loop, object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert len(site.sent) == 2


def test_a_redirect_loop_stops_at_urllibs_repeat_limit(door: WebDoor, clock: _Clock) -> None:
    loop = "https://unknown.example.test/loop"
    site = _Site(clock, {loop: _redirect(loop, loop)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(urllib.error.HTTPError):
            _send(door, loop, object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert len(site.sent) == HTTPRedirectHandler.max_repeats


@pytest.mark.parametrize(
    ("start", "location", "entry_id"),
    [
        ("https://open.example.test/a", "https://www.shop.test/b", "shop"),
        ("https://unknown.example.test/a", "https://www.shop.test/b", "shop"),
        ("https://unknown.example.test/a", "https://open.example.test/b", "open-site"),
    ],
)
def test_a_redirect_into_another_entry_is_refused_by_name(
    start: str, location: str, entry_id: str, door: WebDoor, clock: _Clock
) -> None:
    site = _Site(clock, {start: _redirect(start, location)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(RedirectRefused) as refused:
            _send(door, start, object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert refused.value.reason_code == "redirect_into_another_entry"
    assert refused.value.entry_id == entry_id and entry_id in str(refused.value)
    assert len(site.sent) == 1


@pytest.mark.parametrize(
    ("start", "location"),
    [
        ("https://open.example.test/a", "https://unknown.example.test/b"),
        ("https://unknown.example.test/a", "https://other.example.test/b"),
    ],
)
def test_a_redirect_to_an_unknown_host_is_followed(start: str, location: str, door: WebDoor, clock: _Clock) -> None:
    site = _Site(clock, {start: _redirect(start, location)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        response = _send(door, start, object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert response.url == location


# ── The caller's own hop check (#1392) ───────────────────────────────────


class _OwnRefusal(Exception):
    """The caller's own error for a hop it does not want."""


def test_a_hop_check_sees_the_redirected_url_and_the_next_one(door: WebDoor, clock: _Clock) -> None:
    start, first, second = (
        "https://unknown.example.test/a",
        "https://unknown.example.test/b",
        "https://unknown.example.test/c",
    )
    site = _Site(clock, {start: _redirect(start, first), first: _redirect(first, second)})
    seen: list[tuple[str, str]] = []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        response = _send(
            door, start, object(), clock.wait, redirects=bounded_redirects(3, allow=lambda *hop: seen.append(hop))
        )

    assert response.url == second
    assert seen == [(start, first), (first, second)]


def test_a_hop_the_check_refuses_is_not_sent_counted_or_recorded(door: WebDoor, clock: _Clock) -> None:
    start = "https://www.shop.test/old"
    site = _Site(clock, {start: _redirect(start, "https://eu.shop.test/new")})

    def refuse(_previous: str, _following: str) -> None:
        raise _OwnRefusal("not this hop")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(_OwnRefusal):
            _send(door, start, object(), clock.wait, redirects=bounded_redirects(3, allow=refuse))
        counted = door.request_counts()["shop"]["requests"]
        # The shop's cap is 2: a recorded hop would have used it up.
        _send(door, "https://www.shop.test/other", object(), clock.wait)

    assert counted == 1
    assert [url for _time, _method, url in site.sent] == [start, "https://www.shop.test/other"]


def test_the_door_checks_a_hop_against_the_table_before_the_callers_check(door: WebDoor, clock: _Clock) -> None:
    start = "https://open.example.test/a"
    site = _Site(clock, {start: _redirect(start, "https://closed.example.test/b")})
    seen: list[tuple[str, str]] = []

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(HostRefused):
            _send(
                door, start, object(), clock.wait, redirects=bounded_redirects(3, allow=lambda *hop: seen.append(hop))
            )

    assert seen == []
    assert len(site.sent) == 1


def test_a_rule_without_a_check_follows_as_before(door: WebDoor, clock: _Clock) -> None:
    start, location = "https://open.example.test/a", "https://unknown.example.test/b"
    site = _Site(clock, {start: _redirect(start, location)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        response = _send(door, start, object(), clock.wait, redirects=bounded_redirects(3))

    assert bounded_redirects(3).allow is None and bounded_redirects(3).hop_timeout is None
    assert response.url == location


class _TimedSite(_Site):
    """The fake transport, also recording each request's socket timeout."""

    def __init__(self, clock: _Clock, answers: dict[str, Any] | None = None) -> None:
        super().__init__(clock, answers)
        self.timeouts: list[float] = []

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        self.timeouts.append(timeout)
        return super().__call__(request, timeout, handlers)


def test_each_hop_takes_the_timeout_the_rule_gives_after_the_callers_check(door: WebDoor, clock: _Clock) -> None:
    start, first, second = (
        "https://unknown.example.test/a",
        "https://unknown.example.test/b",
        "https://unknown.example.test/c",
    )
    site = _TimedSite(clock, {start: _redirect(start, first), first: _redirect(first, second)})
    calls: list[str] = []
    timeouts = iter([3.0, 1.5])

    def hop_timeout() -> float:
        calls.append("timeout")
        return next(timeouts)

    rule = bounded_redirects(3, allow=lambda *_hop: calls.append("allow"), hop_timeout=hop_timeout)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        _send(door, start, object(), clock.wait, redirects=rule)

    assert site.timeouts == [5, 3.0, 1.5]
    assert calls == ["allow", "timeout", "allow", "timeout"]


def test_without_a_hop_timeout_every_hop_keeps_the_first_timeout(door: WebDoor, clock: _Clock) -> None:
    start, location = "https://unknown.example.test/a", "https://unknown.example.test/b"
    site = _TimedSite(clock, {start: _redirect(start, location)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        _send(door, start, object(), clock.wait, redirects=bounded_redirects(3))

    assert site.timeouts == [5, 5]


def test_an_admission_counts_what_it_sent_so_a_refusal_before_the_first_call_sent_nothing(
    door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site(clock)
    monkeypatch.setattr(web_door, "transport", site)

    def another_process_used_the_cap(target: Any, _hold: Any) -> Any:
        raise web_door._used_up(target, target.entry)

    with door.admit("https://www.shop.test/a", owner=object(), wait=clock.wait) as admission:
        monkeypatch.setattr(door, "_start", another_process_used_the_cap)
        with pytest.raises(CapUsedUp):
            admission.open(Request("https://www.shop.test/a"), timeout=5)

    assert admission.sent == 0
    assert site.sent == []


def test_an_admission_whose_hop_is_refused_counts_the_request_it_sent(door: WebDoor, clock: _Clock) -> None:
    start = "https://www.shop.test/old"
    site = _Site(clock, {start: _redirect(start, "https://closed.example.test/new")})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with door.admit(start, owner=object(), wait=clock.wait) as admission:
            with pytest.raises(HostRefused):
                admission.open(Request(start), timeout=5, redirects=bounded_redirects(3))

    assert admission.sent == 1


def test_a_handoff_error_names_the_host_not_the_pacing_key(door: WebDoor, clock: _Clock) -> None:
    with ExitStack() as held:
        held.enter_context(door.admit("https://open.example.test/a", 10, owner=object(), wait=clock.wait))
        with pytest.raises(HostHandoffError) as refused:
            with door.lease(
                "https://open.example.test/", 10, owner=object(), wait=clock.wait, request_allowance_seconds=5
            ):
                pass

    assert str(refused.value).startswith("open.example.test was not free")


def _refusals() -> list[WebDoorRefusal]:
    door, clock, found = WebDoor(_policy()), _Clock(), []
    for url in ["https://closed.example.test/", "https://paths.example.test/x", "ftp://x.test/", "https:///x"]:
        try:
            _send(door, url, object(), clock.wait)
        except WebDoorRefusal as refusal:
            found.append(refusal)
    return found


@pytest.mark.parametrize("duplicate", [lambda value: pickle.loads(pickle.dumps(value)), copy.copy, copy.deepcopy])
def test_a_refusal_survives_pickle_and_copy(duplicate: Callable[[Any], Any]) -> None:
    refusals = _refusals()
    assert len(refusals) == 4

    for refusal in refusals:
        twin = duplicate(refusal)
        assert type(twin) is type(refusal)
        assert (str(twin), twin.entry_id, twin.host, twin.basis, twin.reason_code) == (
            str(refusal),
            refusal.entry_id,
            refusal.host,
            refusal.basis,
            refusal.reason_code,
        )


@pytest.mark.parametrize(
    "location", ["http://127.0.0.1:8765/search", "http://localhost/", "http://[::1]/x", "http://127.9.9.9/"]
)
@pytest.mark.parametrize("start", ["https://unknown.example.test/a", "https://open.example.test/a"])
def test_a_redirect_from_a_web_host_to_loopback_is_refused(
    start: str, location: str, door: WebDoor, clock: _Clock
) -> None:
    site = _Site(clock, {start: _redirect(start, location)})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        with pytest.raises(LoopbackRedirectRefused) as refused:
            _send(door, start, object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert refused.value.reason_code == "redirect_to_loopback" and refused.value.entry_id is None
    assert [url for _t, _m, url in site.sent] == [start]


def test_a_redirect_from_loopback_to_loopback_is_followed(door: WebDoor, clock: _Clock) -> None:
    start = "http://127.0.0.1:8765/old"
    site = _Site(clock, {start: _redirect(start, "http://localhost:8765/new")})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(web_door, "transport", site)
        response = _send(door, start, object(), clock.wait, redirects=FOLLOW_REDIRECTS)

    assert response.url == "http://localhost:8765/new"
    assert clock.waits == []


# ── The thread's open admission (#1389) ──────────────────────────────────


@pytest.mark.parametrize(
    "url", ["https://open.example.test/a", "https://unknown.example.test/a", "http://127.0.0.1:8080/a"]
)
def test_a_fetcher_finds_the_open_admission_for_its_url_on_the_admitting_thread_only(
    url: str, door: WebDoor, site: _Site, clock: _Clock
) -> None:
    other_thread: list[Any] = []

    with door.admit(url, owner=object(), wait=clock.wait) as admission:
        # Another URL on the same pacing key finds the same admission.
        assert door.admitted(url.replace("/a", "/b")) is admission
        assert door.admission_for(url) is admission
        worker = threading.Thread(target=lambda: other_thread.append(door.admission_for(url)))
        worker.start()
        worker.join()

    assert other_thread == [None]
    assert door.admission_for(url) is None


def test_admitted_outside_an_admit_names_web_door_admit_and_admission_for_gives_none(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    with door.admit("https://open.example.test/a", owner=object(), wait=clock.wait):
        with pytest.raises(WebDoorUsageError, match="web_door.admit"):
            door.admitted("https://unknown.example.test/a")
    with pytest.raises(WebDoorUsageError, match="web_door.admit"):
        door.admitted("https://open.example.test/a")
    # A refused URL has no admission and raises no refusal here.
    assert door.admission_for("https://closed.example.test/a") is None
    assert site.sent == []


def test_a_nested_admit_for_an_unknown_host_finds_the_innermost_admission(
    door: WebDoor, site: _Site, clock: _Clock
) -> None:
    owner = object()
    url = "https://unknown.example.test/a"

    with door.admit(url, owner=owner, wait=clock.wait) as outer:
        with door.admit(url, owner=owner, wait=clock.wait) as inner:
            assert door.admitted(url) is inner
        assert door.admitted(url) is outer


def test_a_refusal_describes_its_reason_code_and_entry() -> None:
    refusal = HostRefused(
        "closed.example.test", "the host refuses AutoScout", _policy().entry_for_host("closed.example.test")
    )

    assert refusal.describe().startswith(
        "host_refused, Host Policy entry 'closed': Web Door refused closed.example.test"
    )
    assert UrlRefused("", "no host").describe().startswith("url_unreadable: ")


# ── Handlers for the transport's opener (#1390) ───────────────────────────


class _HandlerSite(_Site):
    """The fake transport, also recording the handlers each request reached it with."""

    def __init__(self, clock: _Clock, answers: dict[str, Any] | None = None) -> None:
        super().__init__(clock, answers)
        self.handlers: list[tuple[Any, ...]] = []

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        self.handlers.append(tuple(handlers))
        return super().__call__(request, timeout)


def test_the_callers_handlers_reach_the_transport_on_every_hop(
    door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _HandlerSite(clock, {"https://open.example.test/a": _redirect("https://open.example.test/a", "/b")})
    monkeypatch.setattr(web_door, "transport", site)
    no_proxy = ProxyHandler({})

    _send(door, "https://open.example.test/a", object(), clock.wait, redirects=FOLLOW_REDIRECTS, handlers=(no_proxy,))

    assert [url for _time, _method, url in site.sent] == ["https://open.example.test/a", "https://open.example.test/b"]
    assert site.handlers == [(no_proxy,), (no_proxy,)]


def test_with_no_handlers_the_transport_is_given_none(
    door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _HandlerSite(clock)
    monkeypatch.setattr(web_door, "transport", site)

    _send(door, "https://open.example.test/a", object(), clock.wait)
    with door.admit("https://open.example.test/b", owner=object(), wait=clock.wait) as admission:
        admission.open(Request("https://open.example.test/b"), timeout=5)

    assert site.handlers == [(), ()]


class _FollowingByHand(BaseHandler):
    """A plain handler that follows a 302 itself, through its opener, past the door's hop check and cap."""

    def http_error_302(self, req: Any, fp: Any, code: int, msg: str, headers: Any) -> Any:
        assert self.parent is not None
        return self.parent.open(Request(headers["Location"]))


class _Rewriting(BaseHandler):
    """A plain handler that sends the request to a URL other than the admitted one."""

    def http_request(self, req: Any) -> Any:
        req.full_url = "https://elsewhere.example.test/"
        return req


class _OwnProxy(ProxyHandler):
    """A subclass of an allowed type, which could override anything."""


@pytest.mark.parametrize(
    "handler",
    [
        HTTPRedirectHandler(),
        HTTPRedirectHandler,
        type("Following", (HTTPRedirectHandler,), {})(),
        _FollowingByHand(),
        _Rewriting(),
        _OwnProxy({}),
        ProxyHandler,
        HTTPCookieProcessor,
    ],
    ids=[
        "a redirect handler",
        "the redirect handler class",
        "a redirect handler subclass",
        "a plain handler that follows a 302",
        "a plain handler that rewrites the URL",
        "a ProxyHandler subclass",
        "the ProxyHandler class",
        "the HTTPCookieProcessor class",
    ],
)
def test_a_handler_outside_the_two_allowed_types_is_refused_before_anything_is_sent(
    handler: Any, door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(web_door, "transport", _unreachable)

    with pytest.raises(WebDoorUsageError) as refused:
        _send(door, "https://open.example.test/a", object(), clock.wait, handlers=(ProxyHandler({}), handler))

    shown = handler.__name__ if isinstance(handler, type) else type(handler).__name__
    assert shown in str(refused.value)
    assert "ProxyHandler" in str(refused.value) and "HTTPCookieProcessor" in str(refused.value)


def test_a_proxy_handler_and_a_cookie_processor_reach_the_transport(
    door: WebDoor, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _HandlerSite(clock)
    monkeypatch.setattr(web_door, "transport", site)
    handlers = (ProxyHandler({}), HTTPCookieProcessor())

    _send(door, "https://open.example.test/a", object(), clock.wait, handlers=handlers)

    assert site.handlers == [handlers]


def test_the_real_transport_opens_with_the_callers_handlers_and_follows_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    openers: list[Any] = []

    def offline(opener: Any, request: Any, *args: Any, **kwargs: Any) -> Any:
        openers.append(opener)
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(OpenerDirector, "open", offline)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    no_proxy = ProxyHandler({})

    with pytest.raises(urllib.error.URLError):
        web_door.transport(Request("https://open.example.test/a"), 5, handlers=(no_proxy,))

    [opener] = openers
    assert not [handler for handler in opener.handlers if isinstance(handler, ProxyHandler) and handler.proxies]
    redirects = [handler for handler in opener.handlers if isinstance(handler, HTTPRedirectHandler)]
    assert redirects and all(type(handler) is not HTTPRedirectHandler for handler in redirects)

"""The Amazon list pass sends its page requests through the Web Door (#1390).

The pass's requests are admitted under the one ``amazon`` Host Policy entry,
whatever Amazon site they go to; the page-fetch function opens its request on
a worker thread with the admission the pass holds. A request the door refuses
ends the pass by name and is never retried. The configuration is held to the
Host Policy: a pause below the entry's delay, a request cap above its cap, or
sites outside one allowed entry are refused.

Every request reaches a fake door transport; the pacing clock moves only with
the pauses the pass takes, as time passes in production. Nothing is
requested from Amazon.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from datetime import UTC
from datetime import date
from datetime import datetime
from email.message import Message
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler
from urllib.request import ProxyHandler
from urllib.request import Request

import pytest

from autoscout import amazon_list_pass
from autoscout import web_door
from autoscout.amazon_list_history import HISTORY_DIR_ENV
from autoscout.amazon_list_history import AmazonListHistory
from autoscout.amazon_list_history import ListStatus
from autoscout.amazon_list_pass import AmazonListsConfigError
from autoscout.amazon_list_pass import PassSettings
from autoscout.amazon_list_pass import collect_amazon_lists_command
from autoscout.amazon_list_pass import load_settings
from autoscout.amazon_list_pass import page_fetcher
from autoscout.amazon_list_pass import run_pass
from autoscout.amazon_list_pass import settings_from_mapping
from autoscout.host_policy import HostPolicy
from autoscout.host_policy import committed_policy
from autoscout.host_policy import parse_policy
from autoscout.web_door import CapUsedUp
from autoscout.web_door import WebDoorUsageError
from tests.pacing_clock import moving_pause
from tests.test_issue_1319_amazon_list_pass import PAGE_1
from tests.test_issue_1319_amazon_list_pass import PAGE_2
from tests.test_issue_1319_amazon_list_pass import SHIPPED_CONFIG
from tests.test_issue_1319_amazon_list_pass import _list
from tests.test_issue_1319_amazon_list_pass import _Response

pytestmark = pytest.mark.usefixtures("pacing_clock")

WEDNESDAY = date(2026, 12, 2)
CAPTURED = datetime(2026, 12, 2, 22, 40, 5, tzinfo=UTC)
TEMPLATE = (
    "https://www.{host}/best-sellers-books-Amazon/zgbs/books/{{category}}/ref=zg_bs_pg_{{page}}_books?pg={{page}}"
)
# The committed ``amazon`` entry's delay and cap.
AMAZON_DELAY = 90.0
AMAZON_CAP = 4
# Another Amazon national site, which the same entry covers.
GERMAN_PAGE = "https://www.amazon.de/gp/bestsellers/books"


def _raw(
    *lists: dict[str, Any],
    sites: tuple[str, ...] = ("amazon.com",),
    pause: float = 90,
    max_requests: int = 4,
    allowance: float = 900,
    lists_per_pass: int = 2,
) -> dict[str, Any]:
    return {
        "pause_seconds": pause,
        "request_timeout_seconds": 30,
        "pass_allowance_seconds": allowance,
        "lists_per_pass": lists_per_pass,
        "max_requests_per_pass": max_requests,
        "user_agent": "Mozilla/5.0 (X11; Linux x86_64) Chrome/131.0.0.0 Safari/537.36",
        "marketplaces": {
            site: {"page_url_template": TEMPLATE.format(host=site), "accept_language": "en-US,en;q=0.9"}
            for site in sites
        },
        "lists": list(lists) or [_list("a", 2)],
    }


def _settings(*lists: dict[str, Any], **kwargs: Any) -> PassSettings:
    return settings_from_mapping(_raw(*lists, **kwargs))


def _url(settings: PassSettings, index: int, page: int) -> str:
    return settings.page_url(settings.lists[index], page)


@pytest.fixture
def history(tmp_path: Path) -> AmazonListHistory:
    return AmazonListHistory(tmp_path / "history" / "history.sqlite3")


class Transport:
    """The door's transport: serves list pages by URL, records each request, its thread and its handlers.

    A URL it has no answer for fails the test. *refuse_after* makes it raise
    the door's ``CapUsedUp`` for every request past that many; *first* is
    raised for the first request instead of its answer.
    """

    def __init__(
        self,
        pages: Mapping[str, str | BaseException],
        refuse_after: int | None = None,
        first: BaseException | None = None,
    ) -> None:
        self.pages = dict(pages)
        self.first = first
        self.urls: list[str] = []
        self.handlers: list[tuple[Any, ...]] = []
        self.threads: list[threading.Thread] = []
        self.refuse_after = refuse_after

    def __call__(self, request: Request, timeout: float, handlers: tuple[Any, ...] = ()) -> Any:
        self.urls.append(request.full_url)
        self.handlers.append(tuple(handlers))
        self.threads.append(threading.current_thread())
        if self.refuse_after is not None and len(self.urls) > self.refuse_after:
            entry = committed_policy().entry_for_url(request.full_url)
            raise CapUsedUp("www.amazon.com", "the cap is used up", entry)
        if self.first is not None and len(self.urls) == 1:
            raise self.first
        assert request.full_url in self.pages, f"the transport was reached for {request.full_url}"
        page = self.pages[request.full_url]
        if isinstance(page, BaseException):
            raise page
        return _Response(page.encode("utf-8"), request.full_url)


class PassClock:
    """The pass's monotonic clock and pause: each pause moves it and the pacing clock, and is recorded."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.events: list[Any] = []

    def __call__(self) -> float:
        return self.now

    def pause(self, seconds: float) -> None:
        self.events.append(seconds)
        self.now += seconds
        moving_pause(seconds)


def _pages(settings: PassSettings, *list_indexes: int) -> dict[str, str | BaseException]:
    return {_url(settings, index, page): body for index in list_indexes for page, body in ((1, PAGE_1), (2, PAGE_2))}


def _run(settings: PassSettings, history: AmazonListHistory, clock: PassClock, **kwargs: Any) -> Any:
    return run_pass(
        settings,
        history,
        today=WEDNESDAY,
        now=lambda: CAPTURED,
        fetch=kwargs.pop("fetch", None) or page_fetcher(settings),
        pause=clock.pause,
        monotonic=clock,
        **kwargs,
    )


def _another_run_sends(url: str, times: int = 1) -> None:
    """Another collector's requests to *url* through the door, with a run token of its own."""
    owner = object()
    for _ in range(times):
        web_door.send(Request(url), owner=owner, wait=moving_pause, timeout=5).close()


# --- The pass goes through the door ----------------------------------------------------------


def test_every_request_of_a_pass_reaches_the_door_transport_with_no_proxy_and_no_redirect(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2), _list("b", 77))
    transport = Transport(_pages(settings, 0, 1))
    monkeypatch.setattr(web_door, "transport", transport)

    outcome = _run(settings, history, PassClock())

    assert transport.urls == [_url(settings, index, page) for index in (0, 1) for page in (1, 2)]
    assert list(outcome.stored) == ["a", "b"]
    for handlers in transport.handlers:
        # One ProxyHandler with no proxies, so none from the environment; nothing that follows a redirect.
        assert [type(handler) for handler in handlers] == [ProxyHandler]
        assert handlers[0].proxies == {}
        assert not any(isinstance(handler, HTTPRedirectHandler) for handler in handlers)


def test_a_redirect_reaches_the_pass_as_the_answer_it_is_and_is_not_followed(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2))
    headers = Message()
    headers["Location"] = "https://www.amazon.com/ap/signin"
    redirect = HTTPError(_url(settings, 0, 1), 302, "Found", headers, BytesIO(b""))
    transport = Transport({_url(settings, 0, 1): redirect})
    monkeypatch.setattr(web_door, "transport", transport)

    outcome = _run(settings, history, PassClock())

    assert transport.urls == [_url(settings, 0, 1)]
    assert dict(outcome.failed) == {"a": "amazon_http"}


def test_the_worker_opens_the_request_with_the_admission_the_pass_thread_holds(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2))
    transport = Transport(_pages(settings, 0))
    monkeypatch.setattr(web_door, "transport", transport)
    looked_up: list[threading.Thread] = []
    find = web_door.admitted

    def admitted_on(url: str) -> web_door.Admission:
        looked_up.append(threading.current_thread())
        return find(url)

    monkeypatch.setattr(web_door, "admitted", admitted_on)

    _run(settings, history, PassClock())

    assert looked_up == [threading.current_thread()] * 2
    assert len(transport.threads) == 2 and threading.current_thread() not in transport.threads


def test_the_page_fetch_outside_an_admission_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(_list("a", 2))
    transport = Transport(_pages(settings, 0))
    monkeypatch.setattr(web_door, "transport", transport)

    with pytest.raises(WebDoorUsageError):
        page_fetcher(settings)(_url(settings, 0, 1), 30.0)

    assert transport.urls == []


def test_a_request_given_up_before_its_worker_opened_it_is_never_sent(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    monkeypatch.setattr(amazon_list_pass, "ABANDON_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(amazon_list_pass, "MIN_REQUEST_SECONDS", 0.05)
    settings = _settings(_list("a", 2), _list("b", 77))
    transport = Transport(_pages(settings, 0, 1))
    monkeypatch.setattr(web_door, "transport", transport)
    release, opened = threading.Event(), threading.Event()
    refused: list[BaseException] = []
    build = amazon_list_pass.Request

    def held_request(url: str, **kwargs: Any) -> Request:
        # The worker is held here, before it opens the request, until the pass has given it up.
        release.wait(10)
        return build(url, **kwargs)

    open_admission = web_door.Admission.open

    def watched_open(admission: web_door.Admission, request: Request, **kwargs: Any) -> Any:
        try:
            return open_admission(admission, request, **kwargs)
        except WebDoorUsageError as exc:
            refused.append(exc)
            raise
        finally:
            opened.set()

    monkeypatch.setattr(amazon_list_pass, "Request", held_request)
    monkeypatch.setattr(web_door.Admission, "open", watched_open)
    fetch = page_fetcher(settings)

    outcome = _run(settings, history, PassClock(), fetch=lambda url, _left: fetch(url, 0.05))
    release.set()
    assert opened.wait(10)

    assert dict(outcome.failed) == {"a": "amazon_request_abandoned", "b": "amazon_request_abandoned"}
    assert len(refused) == 1
    assert transport.urls == []


# --- A refusal by the door ends the pass by name -------------------------------------------------


def test_a_cap_used_up_before_the_second_request_ends_the_pass_by_name_and_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2), _list("b", 77))
    first_page = _url(settings, 0, 1)
    transport = Transport({GERMAN_PAGE: "<html></html>", first_page: PAGE_1})
    monkeypatch.setattr(web_door, "transport", transport)
    # Three requests of the four the entry allows in its window, made by another run to another Amazon site.
    _another_run_sends(GERMAN_PAGE, times=AMAZON_CAP - 1)
    clock = PassClock()

    outcome = _run(settings, history, clock)

    # The pass's first request is the fourth; the second is refused before it reaches the transport.
    assert transport.urls == [GERMAN_PAGE] * (AMAZON_CAP - 1) + [first_page]
    assert dict(outcome.failed) == {"a": "amazon_web_door_refused", "b": "amazon_web_door_refused"}
    assert dict(outcome.web_door_refusal) == {"web_door_reason_code": "cap_used_up", "host_policy_entry": "amazon"}
    assert not outcome.retry_used and not outcome.stored
    for list_id in ("a", "b"):
        assert history.list_status("amazon.com", list_id) == ListStatus(
            "failed", "amazon_web_door_refused", WEDNESDAY, None
        )


def test_a_refusal_as_the_request_is_opened_ends_the_pass_and_is_never_retried_as_no_answer(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2), _list("b", 77))
    transport = Transport(_pages(settings, 0, 1), refuse_after=0)
    monkeypatch.setattr(web_door, "transport", transport)

    outcome = _run(settings, history, PassClock())

    assert transport.urls == [_url(settings, 0, 1)]
    assert dict(outcome.failed) == {"a": "amazon_web_door_refused", "b": "amazon_web_door_refused"}
    assert outcome.web_door_refusal["web_door_reason_code"] == "cap_used_up"
    assert not outcome.retry_used


def test_a_retry_refused_as_it_is_opened_is_not_counted_and_ends_the_pass(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2), _list("b", 77))
    # The first request gets no answer; its retry is refused by the door as it is opened.
    transport = Transport(_pages(settings, 0, 1), refuse_after=1, first=TimeoutError("no answer"))
    monkeypatch.setattr(web_door, "transport", transport)

    outcome = _run(settings, history, PassClock())

    assert transport.urls == [_url(settings, 0, 1), _url(settings, 0, 1)]
    assert not outcome.retry_used and outcome.counts()["retry_used"] == 0
    assert dict(outcome.failed) == {"a": "amazon_web_door_refused", "b": "amazon_web_door_refused"}


def test_the_command_reports_the_door_refusal_with_its_reason_code_and_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(HISTORY_DIR_ENV, str(tmp_path / "history"))
    config = tmp_path / "amazon.json"
    config.write_text(json.dumps(_raw(_list("a", 2), _list("b", 77))), encoding="utf-8")
    settings = load_settings(config)
    monkeypatch.setattr(web_door, "transport", Transport(_pages(settings, 0, 1), refuse_after=0))
    clock = PassClock()

    code = collect_amazon_lists_command(
        config, scheduled=True, today=WEDNESDAY, now=lambda: CAPTURED, pause=clock.pause, monotonic=clock
    )

    output = capsys.readouterr().out
    report = json.loads(output[: output.rindex("}") + 1])
    assert code == 2
    assert report["lists_failed"] == {"amazon_web_door_refused": 2}
    assert (report["web_door_reason_code"], report["host_policy_entry"]) == ("cap_used_up", "amazon")
    assert "amazon_web_door_refused" in output.splitlines()[-1]


# --- One queue for every Amazon site -------------------------------------------------------------


def test_another_amazon_sites_request_delays_the_passs_first_request_and_its_own_get_no_wait_beyond_its_pause(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2))
    transport = Transport({GERMAN_PAGE: "<html></html>", **_pages(settings, 0)})
    monkeypatch.setattr(web_door, "transport", transport)
    _another_run_sends(GERMAN_PAGE)
    clock = PassClock()
    fetch = page_fetcher(settings)

    def recorded(url: str, left: float) -> Mapping[str, Any]:
        clock.events.append("request")
        return fetch(url, left)

    outcome = _run(settings, history, clock, fetch=recorded)

    assert clock.events == [AMAZON_DELAY, "request", AMAZON_DELAY, "request"]
    assert list(outcome.stored) == ["a"]


def test_a_wait_for_another_amazon_request_the_allowance_cannot_pay_for_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2), _list("b", 77), allowance=50)
    transport = Transport({GERMAN_PAGE: "<html></html>"})
    monkeypatch.setattr(web_door, "transport", transport)
    _another_run_sends(GERMAN_PAGE)
    clock = PassClock()

    outcome = _run(settings, history, clock)

    assert transport.urls == [GERMAN_PAGE]
    assert clock.events == []
    assert dict(outcome.failed) == {"a": "amazon_time_budget", "b": "amazon_time_budget"}


def test_a_pass_still_sends_at_most_its_cap_the_retry_included(
    monkeypatch: pytest.MonkeyPatch, history: AmazonListHistory
) -> None:
    settings = _settings(_list("a", 2), _list("b", 77), _list("c", 78), lists_per_pass=3)
    # The first request gets no answer and is requested once more: the retry is one of the four.
    transport = Transport(_pages(settings, 0, 1, 2), first=TimeoutError("no answer"))
    monkeypatch.setattr(web_door, "transport", transport)

    outcome = _run(settings, history, PassClock())

    assert transport.urls == [_url(settings, 0, 1), _url(settings, 0, 1), _url(settings, 0, 2), _url(settings, 1, 1)]
    assert outcome.retry_used
    assert dict(outcome.failed) == {"b": "amazon_request_cap", "c": "amazon_request_cap"}


# --- The configuration is held to the Host Policy ------------------------------------------------


def _policy(*entries: dict[str, Any]) -> HostPolicy:
    return parse_policy({"format_version": 1, "entries": list(entries)})


def _entry(entry_id: str, hosts: list[str], access: str = "allowed", **extra: Any) -> dict[str, Any]:
    return {"id": entry_id, "hosts": hosts, "access": access, "min_delay_seconds": 90, "basis": "a test", **extra}


def test_the_committed_configuration_passes_the_committed_host_policy() -> None:
    settings = load_settings(SHIPPED_CONFIG, policy=committed_policy())

    assert (settings.pause_seconds, settings.max_requests_per_pass) == (AMAZON_DELAY, AMAZON_CAP)


@pytest.mark.parametrize("pause", [0, 60, 89.5])
def test_a_pause_below_the_host_policy_delay_is_refused_with_both_numbers(pause: float) -> None:
    with pytest.raises(AmazonListsConfigError) as refused:
        settings_from_mapping(_raw(pause=pause))

    assert refused.value.reason_code == "amazon_config_invalid"
    message = str(refused.value)
    assert "pause_seconds" in message and f"{pause:g}" in message and "'amazon'" in message and "90" in message


def test_a_request_cap_above_the_host_policy_cap_is_refused_with_both_numbers() -> None:
    with pytest.raises(AmazonListsConfigError) as refused:
        settings_from_mapping(_raw(max_requests=AMAZON_CAP + 1))

    assert refused.value.reason_code == "amazon_config_invalid"
    message = str(refused.value)
    assert "max_requests_per_pass 5" in message and "'amazon'" in message and "cap of 4" in message


def test_an_entry_without_a_cap_bounds_only_the_pause() -> None:
    policy = _policy(_entry("shop", ["www.amazon.com"]))

    assert settings_from_mapping(_raw(max_requests=9), policy=policy).max_requests_per_pass == 9


SITES_OUTSIDE_ONE_ENTRY = {
    "a site with no entry": (_policy(_entry("shop", ["www.amazon.com"])), "has no Host Policy entry"),
    "a refused site": (
        _policy(_entry("shop", ["www.amazon.com"]), _entry("closed", ["www.amazon.de"], access="refused")),
        "'closed' refuses",
    ),
    "a second entry": (
        _policy(_entry("shop", ["www.amazon.com"]), _entry("other-shop", ["www.amazon.de"])),
        "different Host Policy entries",
    ),
}


@pytest.mark.parametrize("case", SITES_OUTSIDE_ONE_ENTRY, ids=list(SITES_OUTSIDE_ONE_ENTRY))
def test_sites_outside_one_allowed_host_policy_entry_are_refused(case: str) -> None:
    policy, problem = SITES_OUTSIDE_ONE_ENTRY[case]

    with pytest.raises(AmazonListsConfigError) as refused:
        settings_from_mapping(_raw(sites=("amazon.com", "amazon.de")), policy=policy)

    assert refused.value.reason_code == "amazon_config_invalid"
    assert problem in str(refused.value) and "amazon.de" in str(refused.value)


def test_every_amazon_site_resolves_to_the_one_amazon_entry() -> None:
    settings = _settings(sites=("amazon.com", "amazon.de", "amazon.co.jp"))
    policy = committed_policy()

    resolved = {
        name: policy.entry_for_url(marketplace.page_url_template.format(category=2, page=1))
        for name, marketplace in settings.marketplaces.items()
    }

    assert set(resolved) == {"amazon.com", "amazon.de", "amazon.co.jp"}
    assert {name: entry.id if entry is not None else None for name, entry in resolved.items()} == dict.fromkeys(
        resolved, "amazon"
    )

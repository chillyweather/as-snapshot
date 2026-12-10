"""The Russian-edition lookups, the DNB lookup and the PW issue fetch send through the Web Door (#1394).

Each test crosses the callers' own interfaces (the completion's fetcher, the
weekly check's search functions, the DNB lookup, the PW subscriber client
and pass) and fakes only the door's one seam, ``web_door.transport``. The
door's waits move a fake pacing clock (``tests/pacing_clock.py``), so a
pause is measured as the door keeps it and nothing really sleeps.
"""

from __future__ import annotations

import json
import urllib.request
from email.message import Message
from io import BytesIO
from itertools import pairwise
from pathlib import Path
from typing import Any
from typing import cast
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.request import Request
from urllib.response import addinfourl

import pytest
from test_pw_issue import ARCHIVE
from test_pw_issue import PAGE
from test_pw_issue import READER
from test_pw_issue import TRACKER
from test_pw_issue import collect
from test_pw_issue import setup_pass

from autoscout import cross_process_pacing
from autoscout import door_decisions
from autoscout import elapsed_time
from autoscout import russian_edition_completion
from autoscout import web_door
from autoscout.doctor import pw_status_line
from autoscout.host_policy import committed_policy
from autoscout.host_policy import parse_policy
from autoscout.isbn_author_verification import lookup_author
from autoscout.isbn_author_verification import query_url
from autoscout.pw_issue_fetch import NOT_RUN_SERVER
from autoscout.pw_issue_fetch import WEB_DOOR_REFUSED
from autoscout.pw_issue_fetch import PwError
from autoscout.pw_issue_fetch import SubscriberClient
from autoscout.pw_issue_fetch import fetch_issue
from autoscout.pw_precollection import last_pass_status
from autoscout.russian_edition_completion import OUTCOME_ANSWERED
from autoscout.russian_edition_completion import OUTCOME_FAILED
from autoscout.russian_edition_completion import SOURCE_LITRES
from autoscout.russian_edition_completion import SOURCE_LIVELIB
from autoscout.russian_edition_completion import SOURCE_RSL
from autoscout.russian_edition_completion import SOURCE_WIKIDATA
from autoscout.russian_edition_completion import LiveSourceFetcher
from autoscout.russian_edition_completion import request_interval_seconds
from autoscout.russian_editions import RSL_LOOKUP_DELAY_SECONDS
from autoscout.russian_editions import LookupWaitRefused
from autoscout.russian_editions import book24_live_search_response
from autoscout.russian_editions import litres_live_search_response
from autoscout.russian_editions import rsl_live_search_response
from tests.door_fakes import DoorTransport
from tests.door_fakes import Redirect
from tests.door_fakes import install
from tests.door_fakes import page_response
from tests.door_fakes import redirect
from tests.pacing_clock import PacingClock
from tests.pacing_clock import Pauses

LIVELIB = "https://www.livelib.ru/find/books/x"
LIVELIB_OTHER = "https://www.livelib.ru/find/books/y"
WIKIDATA = "https://www.wikidata.org/w/api.php?action=wbsearchentities&search=x"
LITRES_API = "https://api.litres.ru/foundation/api/search?q=x"
RSL_ROOT = "https://search.rsl.ru"
RSL_TOKEN_PAGE = f"{RSL_ROOT}/ru/search"
RSL_SEARCH = f"{RSL_ROOT}/site/ajax-search?language=ru"
RSL_PAGE = '<html><head><meta name="csrf-token" content="token-1"></head><body></body></html>'
RSL_ANSWER = json.dumps({"TotalHits": 0, "content": '<div class="row rsl-search-results"></div>'})
STORY_FINDER = "https://archives.publishersweekly.com/StoryFinderViewIssue/12345"
PDF = "https://reader.publishersweekly.com/publishers_weekly/20261102/invented.pdf"
READER_HTML = b'<a href="/publishers_weekly/20261102/invented.pdf">PDF</a>'
ISBN = "9780306406157"
TITLE = "Synthetic Book"


def _delay(url: str) -> float:
    entry = committed_policy().entry_for_url(url)
    assert entry is not None
    return entry.min_delay_seconds


@pytest.fixture
def pauses(pacing_clock: PacingClock, monkeypatch: pytest.MonkeyPatch) -> Pauses:
    """The waits of the moved callers (``elapsed_time.sleep``) move the door's clock instead of sleeping."""
    recorded = Pauses()
    monkeypatch.setattr(elapsed_time, "sleep", recorded.append)
    return recorded


class Site(DoorTransport):
    """A fake door transport that records when each request reached it, on the pacing clock."""

    def __init__(self, clock: PacingClock, pages: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(pages, on_request=lambda url: self.times.append((url, clock.now)), **kwargs)
        self.times: list[tuple[str, float]] = []

    def at(self, prefix: str) -> list[float]:
        return [time for url, time in self.times if url.startswith(prefix)]


def _gaps(times: list[float]) -> list[float]:
    return [later - earlier for earlier, later in pairwise(times)]


# ── The Russian-edition completion's requests keep the Host Policy's pauses ──


@pytest.mark.parametrize(
    ("source", "first", "second", "expected"),
    [
        (SOURCE_LIVELIB, LIVELIB, LIVELIB_OTHER, 6.0),
        (SOURCE_WIKIDATA, WIKIDATA, WIKIDATA + "y", 7.0),
        (SOURCE_LITRES, LITRES_API, LITRES_API + "y", 1.0),
    ],
)
def test_two_fetchers_requests_to_one_source_are_the_entrys_pause_apart(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch, source, first, second, expected
):
    site = install(monkeypatch, Site(pacing_clock, {"https://": "<html></html>"}))

    answers = [
        LiveSourceFetcher().fetch(source, first, timeout=20.0),
        LiveSourceFetcher().fetch(source, second, timeout=20.0),
    ]

    assert [answer.outcome for answer in answers] == [OUTCOME_ANSWERED, OUTCOME_ANSWERED]
    assert _delay(first) == expected
    assert _gaps([time for _url, time in site.times]) == [expected]


def test_the_pass_reads_its_pauses_from_the_host_policy(monkeypatch: pytest.MonkeyPatch):
    document = json.loads(Path("configs/host-policy.json").read_text(encoding="utf-8"))
    for entry in document["entries"]:
        entry["min_delay_seconds"] = {"livelib": 11, "wikidata": 13, "litres": 3, "rsl": 0.5}.get(
            entry["id"], entry["min_delay_seconds"]
        )
    policy = parse_policy(document)
    monkeypatch.setattr(russian_edition_completion, "committed_policy", lambda: policy)

    intervals = {source: request_interval_seconds(source) for source in russian_edition_completion.SOURCES}

    # The State Library's entry asks less than the lookup's own second: the larger is kept.
    assert intervals == {
        SOURCE_LIVELIB: 11,
        SOURCE_WIKIDATA: 13,
        SOURCE_LITRES: 3,
        SOURCE_RSL: RSL_LOOKUP_DELAY_SECONDS,
    }


def test_the_committed_pauses_are_the_ones_the_pass_kept_before():
    assert {source: request_interval_seconds(source) for source in russian_edition_completion.SOURCES} == {
        SOURCE_LIVELIB: 6.0,
        SOURCE_WIKIDATA: 7.0,
        SOURCE_RSL: 1.0,
        SOURCE_LITRES: 1.0,
    }


def test_a_door_wait_longer_than_the_request_timeout_fails_the_lookup_with_nothing_sent(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    site = install(monkeypatch, Site(pacing_clock, {"https://": "<html></html>"}))
    LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB, timeout=20.0)

    answer = LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB_OTHER, timeout=5.0)

    assert answer.outcome == OUTCOME_FAILED
    assert site.requests == [LIVELIB]
    assert list(pauses) == []


def test_the_socket_timeout_is_what_the_door_wait_left(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    site = install(monkeypatch, Site(pacing_clock, {"https://": "<html></html>"}))
    LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB, timeout=20.0)
    LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB_OTHER, timeout=20.0)

    assert list(pauses) == [6.0]
    assert site.timeouts == [20.0, 14.0]


def test_a_lookup_wait_refusal_is_a_decision_of_the_moment():
    assert door_decisions.is_of_the_moment(LookupWaitRefused("too long"))


def test_a_redirect_inside_livelib_waits_its_pause_and_one_into_another_entry_is_refused(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    site = install(
        monkeypatch,
        Site(
            pacing_clock,
            {
                LIVELIB: Redirect(LIVELIB_OTHER),
                LIVELIB_OTHER: "<html></html>",
                WIKIDATA: Redirect("https://www.livelib.ru/elsewhere"),
            },
        ),
    )

    moved = LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB, timeout=20.0)
    refused = LiveSourceFetcher().fetch(SOURCE_WIKIDATA, WIKIDATA, timeout=20.0)

    assert moved.outcome == OUTCOME_ANSWERED and refused.outcome == OUTCOME_FAILED
    assert site.times == [(LIVELIB, 1000.0), (LIVELIB_OTHER, 1006.0), (WIKIDATA, 1006.0)]
    assert site.timeouts[:2] == [20.0, 14.0]


def test_a_refused_host_is_a_failed_answer_with_nothing_sent(monkeypatch: pytest.MonkeyPatch):
    site = install(monkeypatch, DoorTransport(default="<html></html>"))

    answer = LiveSourceFetcher().fetch(SOURCE_LIVELIB, "https://www.ourhousebook.ru/search?q=x", timeout=20.0)

    assert answer.outcome == OUTCOME_FAILED
    assert site.requests == []


# ── The State Library's session goes through the door, with its cookie and pause ──


class _CookieSite(urllib.request.HTTPSHandler):
    """A stand-in for search.rsl.ru below urllib's opener: a cookie on the token page, read back on the search."""

    def __init__(self, clock: PacingClock) -> None:
        super().__init__()
        self.clock = clock
        self.seen: list[tuple[str, str | None, float]] = []

    def https_open(self, req: Request) -> Any:
        url = req.full_url
        self.seen.append((url, req.get_header("Cookie") or req.unredirected_hdrs.get("Cookie"), self.clock.now))
        headers = Message()
        if url == RSL_TOKEN_PAGE:
            headers["Location"] = RSL_TOKEN_PAGE + "?lang=ru"
            headers["Set-Cookie"] = "session=abc; Path=/"
            response = addinfourl(BytesIO(b""), headers, url, 302)
            cast(Any, response).msg = "Found"
            return response
        headers["Content-Type"] = "text/html; charset=utf-8"
        body = RSL_PAGE if url.startswith(RSL_TOKEN_PAGE) else RSL_ANSWER
        response = addinfourl(BytesIO(body.encode()), headers, url, 200)
        cast(Any, response).msg = "OK"
        return response


@pytest.fixture
def rsl(pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch) -> _CookieSite:
    """The door's transport, as the real one builds it, over a fake HTTPS handler: urllib's cookie handling runs."""
    site = _CookieSite(pacing_clock)

    def transport(request: Request, timeout: float, handlers: Any = ()) -> Any:
        return urllib.request.build_opener(*handlers, site, web_door._OneHop()).open(request, timeout=timeout)

    monkeypatch.setattr(web_door, "transport", transport)
    return site


def test_the_state_library_session_keeps_its_cookie_through_the_door_and_its_redirect(rsl: _CookieSite):
    text, reason = rsl_live_search_response({}, "author:(Грин Роберт)")

    assert (text, reason) == (RSL_ANSWER, "")
    assert [(url, cookie) for url, cookie, _time in rsl.seen] == [
        (RSL_TOKEN_PAGE, None),
        (RSL_TOKEN_PAGE + "?lang=ru", "session=abc"),
        (RSL_SEARCH, "session=abc"),
    ]


def test_state_library_lookups_are_a_second_apart_and_a_lookups_search_follows_at_once(
    rsl: _CookieSite, monkeypatch: pytest.MonkeyPatch
):
    assert _delay(RSL_TOKEN_PAGE) == 0

    rsl_live_search_response({}, "author:(Грин Роберт)")
    answer = LiveSourceFetcher().fetch(SOURCE_RSL, "author:(Маколей Дэвид)", timeout=20.0)

    assert answer.outcome == OUTCOME_ANSWERED
    times = [time for _url, _cookie, time in rsl.seen]
    assert times == [1000.0, 1000.0, 1000.0, 1001.0, 1001.0, 1001.0]


# ── The weekly check's retailer search: LitRes gets its entry's pause, a host without one none ──


def test_the_weekly_litres_check_had_no_pause_and_now_keeps_the_entrys_after_any_caller(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    site = install(monkeypatch, Site(pacing_clock, {"https://": "<html></html>"}))

    LiveSourceFetcher().fetch(SOURCE_LITRES, LITRES_API, timeout=20.0)
    litres_live_search_response({}, "Атомные привычки")
    litres_live_search_response({}, "Тревожное поколение")

    assert [url.split("?")[0] for url in site.requests] == [
        "https://api.litres.ru/foundation/api/search",
        "https://www.litres.ru/search/",
        "https://www.litres.ru/search/",
    ]
    assert _gaps([time for _url, time in site.times]) == [1.0, 1.0]


def test_book24_has_no_host_policy_entry_and_keeps_no_pause(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    site = install(monkeypatch, Site(pacing_clock, {"https://": "<html></html>"}))
    assert committed_policy().entry_for_url("https://book24.ru/search/") is None

    book24_live_search_response({}, "Атомные привычки")
    book24_live_search_response({}, "Тревожное поколение")

    assert _gaps([time for _url, time in site.times]) == [0.0]
    assert list(pauses) == []


def test_a_weekly_check_whose_door_wait_does_not_fit_fails_by_name_with_nothing_sent(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    site = install(monkeypatch, Site(pacing_clock, {"https://": "<html></html>"}))
    LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB, timeout=20.0)
    litres_live_search_response({}, "x")

    text, reason = litres_live_search_response({"timeout_seconds": 0.5}, "y")

    assert text == "" and reason.startswith("LitRes live check failed: the Web Door's wait")
    assert len(site.requests) == 2


# ── The DNB author lookup ──


def _dnb_answer() -> str:
    from test_isbn_author_verification import _xml

    return str(_xml())


def test_the_dnb_lookup_sends_one_request_through_the_door(monkeypatch: pytest.MonkeyPatch):
    site = install(monkeypatch, DoorTransport({query_url(ISBN): _dnb_answer()}, content_type="application/xml"))

    evidence = lookup_author(ISBN, TITLE)

    assert evidence["author"] == "Sample Author"
    assert site.calls == [{"url": query_url(ISBN), "timeout": 15}]


def test_the_dnb_lookup_follows_no_redirect(monkeypatch: pytest.MonkeyPatch):
    site = install(monkeypatch, DoorTransport({query_url(ISBN): Redirect("https://services.dnb.de/elsewhere")}))

    with pytest.raises(HTTPError) as raised:
        lookup_author(ISBN, TITLE)

    assert raised.value.code == 302
    assert site.requests == [query_url(ISBN)]


# ── The PW issue fetch ──


class _PwSite:
    """The PW hosts at the door's seam: one hop per call, a session cookie set by the archive and read back after it."""

    def __init__(self, pages: dict[str, Any]) -> None:
        self.pages = pages
        self.requests: list[str] = []
        self.cookies: list[str | None] = []

    def __call__(self, request: Request, timeout: float, handlers: Any = ()) -> Any:
        url = request.full_url
        self.requests.append(url)
        jars = [handler.cookiejar for handler in handlers if isinstance(handler, urllib.request.HTTPCookieProcessor)]
        assert len(jars) == 1
        jar = jars[0]
        jar.add_cookie_header(request)
        self.cookies.append(request.unredirected_hdrs.get("Cookie"))
        answer = self.pages[url]
        if isinstance(answer, int):
            raise HTTPError(url, answer, "Refused", Message(), BytesIO(b""))
        if isinstance(answer, tuple):
            status, location = answer
            raise redirect(url, location, status=status)
        if isinstance(answer, Redirect):
            error = redirect(url, str(answer))
            if url == ARCHIVE:
                error.headers["Set-Cookie"] = "pw-session=s1; Domain=.publishersweekly.com; Path=/"
                jar.extract_cookies(cast(Any, error), request)
            raise error
        return page_response(url, answer, content_type="application/octet-stream")


def _chain(**changes: Any) -> dict[str, Any]:
    pages: dict[str, Any] = {
        TRACKER: Redirect(ARCHIVE),
        ARCHIVE: Redirect(STORY_FINDER),
        STORY_FINDER: Redirect(READER),
        READER: READER_HTML,
        PDF: b"%PDF-synthetic",
    }
    pages.update(changes)
    return pages


def test_the_pw_issue_is_fetched_through_the_door_hop_by_hop_with_the_session_cookie(
    monkeypatch: pytest.MonkeyPatch,
):
    site = _PwSite(_chain())
    monkeypatch.setattr(web_door, "transport", site)
    read: list[bytes] = []

    def reader(path: Path) -> list[str]:
        read.append(path.read_bytes())
        return [PAGE]

    pages = fetch_issue(SubscriberClient(10.0), TRACKER, "2026-11-02", 1000, text_reader=reader)

    assert pages == [PAGE] and read == [b"%PDF-synthetic"]
    assert site.requests == [TRACKER, ARCHIVE, STORY_FINDER, READER, PDF]
    assert site.cookies == [None, None, "pw-session=s1", "pw-session=s1", "pw-session=s1"]
    assert web_door.request_counts().keys() == {"pw-sailthru", "pw-archives", "pw-reader"}


@pytest.mark.parametrize(
    "link", ["https://unrelated.example/collect", "https://archives.publishersweekly.com/Account/ExpressLogin"]
)
def test_a_pw_link_outside_the_allowed_hosts_and_paths_is_refused_before_any_request(
    monkeypatch: pytest.MonkeyPatch, link: str
):
    site = _PwSite({})
    monkeypatch.setattr(web_door, "transport", site)

    with pytest.raises(PwError, match="^pw_subscriber_link_rejected$"):
        SubscriberClient(10.0).open(link)

    assert site.requests == []


@pytest.mark.parametrize(
    "target", ["https://archives.publishersweekly.com/Account/ExpressLogin", "https://www.npr.org/books"]
)
def test_a_pw_redirect_outside_the_fetchs_rule_is_refused_before_it_is_sent(
    monkeypatch: pytest.MonkeyPatch, target: str
):
    site = _PwSite(_chain(**{ARCHIVE: Redirect(target)}))
    monkeypatch.setattr(web_door, "transport", site)

    with pytest.raises(PwError, match="^pw_subscriber_link_rejected$"):
        SubscriberClient(10.0).open(TRACKER)

    assert site.requests == [TRACKER, ARCHIVE]


def test_a_pw_redirect_the_door_refuses_is_refused_with_nothing_sent_for_it(monkeypatch: pytest.MonkeyPatch):
    document = json.loads(Path("configs/host-policy.json").read_text(encoding="utf-8"))
    for entry in document["entries"]:
        if entry["id"] == "pw-reader":
            entry["access"] = "refused"
            del entry["allowed_paths"], entry["run_server_only"]
    monkeypatch.setattr(web_door, "_DEFAULT", web_door.WebDoor(parse_policy(document)))
    site = _PwSite(_chain())
    monkeypatch.setattr(web_door, "transport", site)

    with pytest.raises(PwError, match=f"^{WEB_DOOR_REFUSED}$"):
        SubscriberClient(10.0).open(TRACKER)

    assert site.requests == [TRACKER, ARCHIVE, STORY_FINDER]


@pytest.mark.parametrize("status", [401, 403, 410])
def test_a_refused_subscriber_link_is_not_retried(monkeypatch: pytest.MonkeyPatch, status: int):
    site = _PwSite(_chain(**{ARCHIVE: status}))
    monkeypatch.setattr(web_door, "transport", site)

    with pytest.raises(PwError, match="^pw_subscriber_link_rejected$"):
        SubscriberClient(10.0).open(TRACKER)

    assert site.requests == [TRACKER, ARCHIVE]


def test_off_the_run_server_the_pw_fetch_is_refused_by_name_with_nothing_sent(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")
    site = _PwSite(_chain())
    monkeypatch.setattr(web_door, "transport", site)

    with pytest.raises(PwError, match=f"^{NOT_RUN_SERVER}$"):
        SubscriberClient(10.0).open(TRACKER)

    assert site.requests == []


def test_off_the_run_server_the_pw_pass_stops_by_name_and_keeps_the_issue_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")
    site = _PwSite(_chain())
    monkeypatch.setattr(web_door, "transport", site)
    config, declaration, mailbox = setup_pass(tmp_path)

    with pytest.raises(PwError, match=f"^{NOT_RUN_SERVER}$"):
        collect(config, mailbox, text_reader=lambda path: [PAGE])

    attempt = json.loads(Path(declaration["attempt_file"]).read_text(encoding="utf-8"))
    assert (attempt["status"], attempt["reason_code"], attempt["issues_failed"]) == ("failed", NOT_RUN_SERVER, [])
    assert not Path(declaration["collection_file"]).exists()
    assert site.requests == []

    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, cross_process_pacing.RUN_SERVER)
    report = collect(config, mailbox, text_reader=lambda path: [PAGE])

    assert report["issues_collected"] == ["2026-11-02"]


def test_the_doctor_names_the_refusal_off_the_run_server_without_asking_to_verify_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, "development")
    monkeypatch.setattr(web_door, "transport", _PwSite(_chain()))
    config, declaration, mailbox = setup_pass(tmp_path)
    with pytest.raises(PwError):
        collect(config, mailbox, text_reader=lambda path: [PAGE])
    weekly = _weekly_config(tmp_path, config)

    line = pw_status_line(last_pass_status(weekly) or {})

    assert "только на сервере поиска" in line
    assert NOT_RUN_SERVER not in line and "подтвердите" not in line


def _weekly_config(tmp_path: Path, pw_config: Path) -> Path:
    weekly = tmp_path / "weekly" / "current-weekly.json"
    weekly.parent.mkdir()
    (weekly.parent / "pw-issue-pdf.json").write_text(pw_config.read_text(encoding="utf-8"), encoding="utf-8")
    weekly.write_text("{}", encoding="utf-8")
    return weekly


# ── Review round 1: the PW chain stops as urllib's did ──


def _pw_client_on(monkeypatch: pytest.MonkeyPatch, pages: dict[str, Any]) -> _PwSite:
    site = _PwSite(pages)
    monkeypatch.setattr(web_door, "transport", site)
    return site


def test_a_tracker_that_redirects_to_itself_sends_what_urllib_sent_and_fails_the_download(
    monkeypatch: pytest.MonkeyPatch,
):
    site = _pw_client_on(monkeypatch, {TRACKER: Redirect(TRACKER)})

    with pytest.raises(PwError, match="^pw_download_failed$"):
        SubscriberClient(10.0).open(TRACKER)

    # urllib follows a URL at most max_repeats (4) times: the request and four hops.
    assert site.requests == [TRACKER] * 5


def test_a_two_url_loop_sends_what_urllib_sent_and_fails_the_download(monkeypatch: pytest.MonkeyPatch):
    site = _pw_client_on(monkeypatch, {TRACKER: Redirect(ARCHIVE), ARCHIVE: Redirect(TRACKER)})

    with pytest.raises(PwError, match="^pw_download_failed$"):
        SubscriberClient(10.0).open(TRACKER)

    assert site.requests == [TRACKER] + [ARCHIVE, TRACKER] * 4


def test_a_chain_longer_than_urllibs_limit_fails_the_download_not_as_a_rejected_link(
    monkeypatch: pytest.MonkeyPatch,
):
    issues = [f"https://archives.publishersweekly.com/StoryFinderViewIssue/{number}" for number in range(1, 14)]
    pages: dict[str, Any] = {TRACKER: Redirect(issues[0])}
    pages.update({url: Redirect(following) for url, following in pairwise(issues)})
    site = _pw_client_on(monkeypatch, pages)

    with pytest.raises(PwError, match="^pw_download_failed$"):
        SubscriberClient(10.0).open(TRACKER)

    # The request and urllib's max_redirections (10) hops.
    assert site.requests == [TRACKER, *issues[:10]]


@pytest.mark.parametrize("status", [301, 303, 307, 308])
def test_every_redirect_status_urllib_follows_is_followed(monkeypatch: pytest.MonkeyPatch, status: int):
    site = _pw_client_on(monkeypatch, _chain(**{ARCHIVE: (status, STORY_FINDER)}))

    response = SubscriberClient(10.0).open(TRACKER)

    assert response.geturl() == READER
    assert site.requests == [TRACKER, ARCHIVE, STORY_FINDER, READER]


def test_a_relative_location_is_resolved_against_the_request(monkeypatch: pytest.MonkeyPatch):
    site = _pw_client_on(monkeypatch, _chain(**{ARCHIVE: Redirect("/StoryFinderViewIssue/12345")}))

    SubscriberClient(10.0).open(TRACKER)

    assert site.requests == [TRACKER, ARCHIVE, STORY_FINDER, READER]


# ── Review round 1: a PW request the door refuses stops the pass ──


def _door_refusing(monkeypatch: pytest.MonkeyPatch, entry_id: str) -> None:
    document = json.loads(Path("configs/host-policy.json").read_text(encoding="utf-8"))
    for entry in document["entries"]:
        if entry["id"] == entry_id:
            entry["access"] = "refused"
            entry.pop("allowed_paths", None)
            entry.pop("run_server_only", None)
    monkeypatch.setattr(web_door, "_DEFAULT", web_door.WebDoor(parse_policy(document)))


def test_a_pw_request_the_door_refuses_stops_the_pass_and_both_issues_are_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from datetime import UTC
    from datetime import datetime

    from test_pw_issue import IssueClient
    from test_pw_issue import issue_header
    from test_pw_issue import numbered_pages

    config, declaration, mailbox = setup_pass(tmp_path)
    mailbox.headers = [
        issue_header(4, "October 26, 2026", datetime(2026, 10, 27, tzinfo=UTC)),
        issue_header(5, "November 2, 2026", datetime(2026, 11, 3, tzinfo=UTC)),
    ]
    _door_refusing(monkeypatch, "pw-reader")
    site = _pw_client_on(monkeypatch, _chain())

    with pytest.raises(PwError, match=f"^{WEB_DOOR_REFUSED}$"):
        collect(config, mailbox, text_reader=lambda path: [PAGE])

    assert site.requests == [TRACKER, ARCHIVE, STORY_FINDER]
    attempt = json.loads(Path(declaration["attempt_file"]).read_text(encoding="utf-8"))
    assert attempt["stop_reason"] == WEB_DOOR_REFUSED
    assert attempt["issues_failed"] == [{"issue_date": "2026-10-26", "reason_code": WEB_DOOR_REFUSED}]
    saved = json.loads(Path(declaration["collection_file"]).read_text(encoding="utf-8"))
    assert (saved["skipped_issues"], saved["retry_issues"], saved["untried_issues"]) == (
        [],
        ["2026-10-26"],
        ["2026-11-02"],
    )

    later = collect(config, mailbox, client=IssueClient(["20261102", "20261026"]), text_reader=numbered_pages())

    assert sorted(later["issues_collected"]) == ["2026-10-26", "2026-11-02"]


def test_the_doctor_names_the_host_policy_refusal_without_asking_to_verify_the_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    config, _declaration, mailbox = setup_pass(tmp_path)
    _door_refusing(monkeypatch, "pw-reader")
    _pw_client_on(monkeypatch, _chain())
    with pytest.raises(PwError):
        collect(config, mailbox, text_reader=lambda path: [PAGE])

    line = pw_status_line(last_pass_status(_weekly_config(tmp_path, config)) or {})

    assert "Host Policy" in line
    assert WEB_DOOR_REFUSED not in line and "подтвердите" not in line


@pytest.mark.parametrize("reason_code", [NOT_RUN_SERVER, WEB_DOOR_REFUSED])
def test_the_pw_command_tells_what_to_do_after_a_door_refusal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reason_code: str
):
    from autoscout import pw_precollection

    def refused(*_args: Any, **_kwargs: Any) -> Any:
        raise PwError(reason_code)

    monkeypatch.setattr(pw_precollection, "run_pass", refused)

    assert pw_precollection.collect_pw_issue_command(Path("unused.json")) == 2
    report = json.loads(capsys.readouterr().out)
    assert report["reason_code"] == reason_code
    own, other = ("run server", "Host Policy") if reason_code == NOT_RUN_SERVER else ("Host Policy", "run server")
    assert own in report["next_action"] and other not in report["next_action"]
    assert "verif" not in report["next_action"].replace("needs no verification", "")


# ── Review round 1: the Russian-edition pass paces as the door does ──


def _livelib_pass(
    pacing_clock: PacingClock,
    monkeypatch: pytest.MonkeyPatch,
    books: int,
    *,
    duration: float = 2.0,
    failing: int = 0,
    **kwargs: Any,
) -> tuple[Any, Site, Pauses]:
    from russian_edition_support import LIVELIB_EMPTY
    from russian_edition_support import FakeMatcher
    from russian_edition_support import book

    def took(url: str) -> None:
        site.times.append((url, pacing_clock.now))
        pacing_clock.advance(duration)
        if len(site.times) <= failing:
            # The request went out and failed on the way back.
            raise URLError("connection reset")

    site = install(monkeypatch, Site(pacing_clock, {"https://www.livelib.ru/": LIVELIB_EMPTY}))
    site.on_request = took
    own_pauses = Pauses()
    report = russian_edition_completion.complete_russian_editions(
        [book(f"c-{index}", f"Book {index}", f"Author Number{index}") for index in range(books)],
        fetcher=LiveSourceFetcher(),
        matcher=FakeMatcher({}),
        today=__import__("datetime").date(2026, 12, 9),
        enabled_sources=(SOURCE_LIVELIB, SOURCE_RSL),
        monotonic=pacing_clock,
        sleeper=own_pauses.append,
        **kwargs,
    )
    return report, site, own_pauses


def test_in_a_pass_alone_the_door_waits_nothing_and_every_request_keeps_its_whole_timeout(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    report, site, own_pauses = _livelib_pass(pacing_clock, monkeypatch, 3)

    assert report.sources[SOURCE_LIVELIB]["failed"] == 0
    assert site.timeouts == [russian_edition_completion.REQUEST_TIMEOUT_SECONDS] * 3
    # The pass waits LiveLib's 6 seconds from the end of each 2-second request; the door waits nothing.
    assert list(own_pauses) == [6.0, 6.0]
    assert list(pauses) == []
    assert _gaps([time for _url, time in site.times]) == [8.0, 8.0]


def test_the_end_of_the_budget_stops_the_pass_before_the_lookup_never_as_a_failed_lookup(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    report, site, _own = _livelib_pass(pacing_clock, monkeypatch, 3, budget_seconds=7.0)

    assert len(site.requests) == 1
    assert report.budget_exhausted == 2
    assert report.sources[SOURCE_LIVELIB]["failed"] == 0


def test_a_lookup_with_nothing_sent_is_failed_but_not_a_request_made(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    from autoscout.russian_edition import LIVELIB_SEARCH_DATE_FIELD

    _door_refusing(monkeypatch, "livelib")

    report, site, _own = _livelib_pass(pacing_clock, monkeypatch, 2, max_livelib_searches=1)

    assert site.requests == []
    counts = report.sources[SOURCE_LIVELIB]
    # Both books were asked, so the refused first one took no slot of the ceiling of one search.
    assert (counts["failed"], counts["not_asked"]) == (2, 0)
    assert not any(LIVELIB_SEARCH_DATE_FIELD in fields for fields in report.learned.values())
    # A failed answer leaves the book open; it is never "not found".
    assert (report.no_find, report.not_completed) == (0, 2)


def test_a_door_wait_that_does_not_fit_sends_nothing_and_says_so(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    site = install(monkeypatch, Site(pacing_clock, {"https://": "<html></html>"}))
    # Another caller's request to LiveLib that declared a 100-second delay: the next waits that long.
    with web_door.admit(LIVELIB, 100.0, owner=object(), wait=pauses.append) as admission:
        admission.open(Request(LIVELIB), timeout=20.0).close()

    answer = LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB_OTHER, timeout=20.0)

    assert (answer.outcome, answer.sent) == (OUTCOME_FAILED, False)
    assert site.requests == [LIVELIB]


def test_a_door_wait_of_exactly_the_timeout_leaves_no_time_and_is_refused(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    site = install(monkeypatch, Site(pacing_clock, {"https://": "<html></html>"}))
    LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB, timeout=20.0)

    exactly = LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB_OTHER, timeout=6.0)
    just_more = LiveSourceFetcher().fetch(SOURCE_LIVELIB, LIVELIB_OTHER, timeout=6.5)

    assert (exactly.outcome, exactly.sent) == (OUTCOME_FAILED, False)
    assert just_more.outcome == OUTCOME_ANSWERED
    assert site.timeouts == [20.0, 0.5]


def test_a_state_library_lookup_the_door_refuses_fails_the_weekly_check_and_is_unsent(
    monkeypatch: pytest.MonkeyPatch,
):
    from autoscout.russian_editions import UnsentReason
    from autoscout.russian_editions import apply_live_rsl_checks

    _door_refusing(monkeypatch, "rsl")
    site = install(monkeypatch, DoorTransport(default=RSL_ANSWER))
    check = {"name": "RSL", "family": "russian-library-catalog", "url": "https://search.rsl.ru/", "enable_live": True}
    candidate = {
        "identity_key": "k",
        "candidate_id": "c",
        "title": "Атомные привычки",
        "primary_authors": ["Джеймс Клир"],
    }

    text, reason = rsl_live_search_response({}, "author:(Клир Джеймс)")
    evidence = apply_live_rsl_checks([candidate], [check], "2026-12-09", None, None)

    assert text == "" and isinstance(reason, UnsentReason)
    assert check["live_run_status"] == "failed"
    assert evidence[0].candidates[0][1].status == "failed"
    assert LiveSourceFetcher().fetch(SOURCE_RSL, "author:(Клир Джеймс)", timeout=20.0).sent is False
    assert site.requests == []


def test_a_retailer_search_stops_at_the_redirect_limit(monkeypatch: pytest.MonkeyPatch):
    hops = [f"https://book24.ru/search/{number}" for number in range(1, 14)]
    pages: dict[str, Any] = {"https://book24.ru/search/?": Redirect(hops[0])}
    pages.update({url: Redirect(following) for url, following in pairwise(hops)})
    site = install(monkeypatch, DoorTransport(pages))

    text, reason = book24_live_search_response({}, "Атомные привычки")

    assert (text, reason) == ("", "Book24 live check failed: HTTP 302")
    assert len(site.requests) == 11


def test_a_state_library_lookup_whose_search_is_refused_after_its_page_went_out_was_sent(
    monkeypatch: pytest.MonkeyPatch,
):
    from autoscout.russian_editions import UnsentReason

    document = json.loads(Path("configs/host-policy.json").read_text(encoding="utf-8"))
    for entry in document["entries"]:
        if entry["id"] == "rsl":
            entry["allowed_paths"] = ["/ru/search"]
    monkeypatch.setattr(web_door, "_DEFAULT", web_door.WebDoor(parse_policy(document)))
    site = install(monkeypatch, DoorTransport(default=RSL_PAGE))

    text, reason = rsl_live_search_response({}, "author:(Клир Джеймс)")

    assert site.requests == [RSL_TOKEN_PAGE]
    assert text == "" and reason.startswith("RSL live check failed") and not isinstance(reason, UnsentReason)
    assert LiveSourceFetcher().fetch(SOURCE_RSL, "author:(Клир Джеймс)", timeout=20.0).sent is True


# ── Review round 2 ──


def test_a_door_refusal_after_another_failure_still_names_the_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from datetime import UTC
    from datetime import datetime

    from test_pw_issue import IssueClient
    from test_pw_issue import issue_header

    config, _declaration, mailbox = setup_pass(tmp_path)
    mailbox.headers = [
        issue_header(3, "October 19, 2026", datetime(2026, 10, 20, tzinfo=UTC)),
        issue_header(4, "October 26, 2026", datetime(2026, 10, 27, tzinfo=UTC)),
        issue_header(5, "November 2, 2026", datetime(2026, 11, 3, tzinfo=UTC)),
    ]
    client = IssueClient(
        ["20261019", "20261026", "20261102"],
        fail={"20261019": PwError("pw_download_failed"), "20261026": PwError(WEB_DOOR_REFUSED)},
    )

    with pytest.raises(PwError, match=f"^{WEB_DOOR_REFUSED}$"):
        collect(config, mailbox, client=client, text_reader=lambda path: [PAGE])

    # The third issue was not tried.
    assert len(client.calls) == 2
    line = pw_status_line(last_pass_status(_weekly_config(tmp_path, config)) or {})
    assert "Host Policy" in line and "не скачался" not in line


def _weekly_pw_problem(tmp_path: Path, stamps: list[str], fail: dict[str, Exception]) -> dict[str, str]:
    from test_issue_956_weekly_pw_pass import NOV_2
    from test_issue_956_weekly_pw_pass import OCT_19
    from test_issue_956_weekly_pw_pass import OCT_26
    from test_issue_956_weekly_pw_pass import SOURCE_NAME
    from test_issue_956_weekly_pw_pass import _stage
    from test_pw_issue import IssueClient

    from autoscout.pw_precollection import weekly_source_problem

    report = _stage(tmp_path, [OCT_19, OCT_26, NOV_2][: len(stamps)], IssueClient(stamps, fail=fail))
    problem = weekly_source_problem(report, SOURCE_NAME)
    assert problem is not None
    return problem


@pytest.mark.parametrize(
    ("stamps", "refused", "status"),
    [
        (["20261019", "20261026"], "20261019", "failed"),
        (["20261019", "20261026", "20261102"], "20261026", "incomplete"),
    ],
    ids=["nothing collected", "one collected then refused"],
)
def test_the_weekly_problem_for_a_door_refusal_never_asks_to_verify_the_account(
    tmp_path: Path, stamps: list[str], refused: str, status: str
):
    from autoscout.russian_workflow import source_problem_message

    problem = _weekly_pw_problem(tmp_path, stamps, {refused: PwError(WEB_DOOR_REFUSED)})

    assert problem["status"] == status
    assert WEB_DOOR_REFUSED in problem["reason"]
    assert "editor_detail" not in problem
    assert "подтвердите" not in source_problem_message([cast(Any, problem)])


@pytest.mark.parametrize(
    ("stamps", "refused", "status"),
    [
        (["20261019", "20261026"], "20261019", "failed"),
        (["20261019", "20261026", "20261102"], "20261026", "incomplete"),
    ],
    ids=["nothing collected", "one collected then refused"],
)
def test_the_weekly_problem_for_a_rejected_link_still_asks_to_verify_the_account(
    tmp_path: Path, stamps: list[str], refused: str, status: str
):
    from autoscout.pw_precollection import REFUSED_LINK_EDITOR_DETAIL

    rejected = HTTPError("https://example.invalid", 403, "Forbidden", Message(), BytesIO(b""))
    problem = _weekly_pw_problem(tmp_path, stamps, {refused: rejected})

    assert problem["status"] == status
    assert problem["editor_detail"] == REFUSED_LINK_EDITOR_DETAIL


def test_a_livelib_request_that_failed_after_it_went_out_was_made(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    report, site, own_pauses = _livelib_pass(pacing_clock, monkeypatch, 2, failing=1, max_livelib_searches=1)

    counts = report.sources[SOURCE_LIVELIB]
    # The failed request took the ceiling's one slot, so the second book was not asked.
    assert (counts["failed"], counts["not_asked"]) == (1, 1)
    assert len(site.requests) == 1


def test_after_a_livelib_request_that_failed_on_the_way_back_the_next_waits_the_pause(
    pacing_clock: PacingClock, pauses: Pauses, monkeypatch: pytest.MonkeyPatch
):
    report, site, own_pauses = _livelib_pass(pacing_clock, monkeypatch, 2, failing=1)

    assert report.sources[SOURCE_LIVELIB]["failed"] == 1
    assert list(own_pauses) == [6.0]
    assert _gaps([time for _url, time in site.times]) == [8.0]


def test_a_wikidata_request_that_failed_after_it_went_out_is_failed_and_sent(monkeypatch: pytest.MonkeyPatch):
    site = install(monkeypatch, DoorTransport({}))

    answer = LiveSourceFetcher().fetch(SOURCE_WIKIDATA, WIKIDATA, timeout=20.0)

    assert (answer.outcome, answer.sent) == (OUTCOME_FAILED, True)
    assert site.requests == [WIKIDATA]

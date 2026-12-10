"""The capture transport, the collectors and the source probe send through the Web Door (#1393).

Every test replaces only the door's transport (``door_seam``), so the real
door decides what is refused, paced and counted.
"""

from __future__ import annotations

import ast
from itertools import pairwise
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import autoscout.source_collectors as collectors
from autoscout import cross_process_pacing
from autoscout import host_pacing
from autoscout import list_page_run
from autoscout import web_door
from autoscout.capture_deadline import CAPTURE_DEADLINE_KEY
from autoscout.capture_deadline import CaptureDeadline
from autoscout.runtime_budget import capture_source_allowance_for
from autoscout.source_collection import SourceCollection
from autoscout.source_collection import source_run_record
from autoscout.source_collectors import CollectorRunError
from autoscout.source_collectors import fetch_agent_source_page
from autoscout.source_collectors.bookpage import live_bookpage_response
from autoscout.source_collectors.nonfiction_fr import NonfictionFrCollector
from autoscout.source_collectors.nonfiction_fr import live_nonfiction_fr_rss
from autoscout.source_collectors.npr import live_npr_response
from autoscout.source_probe import run_source_candidate_probe
from autoscout.source_problem_notes import source_problem_notes
from tests import test_source_amazon_charts as us
from tests import test_source_amazon_de_charts as de
from tests.door_fakes import DoorSeam
from tests.door_fakes import DoorTransport
from tests.door_fakes import Redirect
from tests.door_fakes import page_response
from tests.door_fakes import redirect
from tests.pacing_clock import Pauses
from tests.pacing_clock import moving_pause

PACKAGE = Path(__file__).resolve().parents[1] / "autoscout"
REFUSED_URL = "https://www.npr.org/sections/books/"
AMAZON_DELAY = web_door.committed_door().policy.entry_for_url(us.LANDING_URL).min_delay_seconds  # type: ignore[union-attr]


class NothingSent(DoorTransport):
    """A transport that fails the test if any request reaches it."""

    def __call__(self, request: Any, timeout: float, handlers: Any = ()) -> Any:
        raise AssertionError(f"the Web Door sent {request.full_url}; it should have refused it first")


# ── The package no longer exposes urlopen ──────────────────────────────────


def test_the_collectors_package_has_no_urlopen_so_a_patch_of_it_fails() -> None:
    assert not hasattr(collectors, "urlopen")
    with pytest.raises(AttributeError):
        pytest.MonkeyPatch().setattr(collectors, "urlopen", lambda *_args, **_kwargs: None)
    with pytest.raises(AttributeError), mock.patch("autoscout.source_collectors.urlopen"):
        pass


@pytest.mark.parametrize(
    "module",
    ["source_probe.py", "source_collectors/agent_fetch.py"],
)
def test_no_code_chooses_a_redirect_rule_by_comparing_openers(module: str) -> None:
    """The probe and the shared fetch state their redirect rule; neither compares an opener with a global."""
    tree = ast.parse((PACKAGE / module).read_text(encoding="utf-8"))
    compared = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and any(isinstance(op, ast.Is | ast.IsNot) for op in node.ops)
        and any(
            "urlopen" in ast.unparse(side) or "opener" in ast.unparse(side) for side in [node.left, *node.comparators]
        )
    ]
    assert compared == []


# ── Each moved path sends through the door: a refused host is never sent ───


def test_the_shared_page_fetch_never_sends_a_refused_host(door_seam: DoorSeam, tmp_path: Path) -> None:
    door_seam.transport(NothingSent())
    with pytest.raises(CollectorRunError) as refused:
        fetch_agent_source_page(tmp_path / "config.json", tmp_path, {"name": "Refused", "url": REFUSED_URL})
    assert refused.value.debug_metadata["safe_failure_status"] == "web_door_refused"
    assert refused.value.debug_metadata["web_door_reason_code"] == "host_refused"
    assert refused.value.debug_metadata["host_policy_entry"] == "npr-www"


def test_nonfiction_fr_never_sends_a_refused_host(door_seam: DoorSeam) -> None:
    door_seam.transport(NothingSent())
    with pytest.raises(CollectorRunError) as refused:
        live_nonfiction_fr_rss({"enable_live": True, "url": "https://www.aladin.co.kr/rss.xml"})
    assert refused.value.debug_metadata["safe_failure_status"] == "web_door_refused"
    assert refused.value.debug_metadata["host_policy_entry"] == "aladin"


@pytest.mark.parametrize("collect", [live_npr_response, live_bookpage_response], ids=["npr", "bookpage"])
def test_each_legacy_collector_never_sends_a_refused_host(door_seam: DoorSeam, tmp_path: Path, collect: Any) -> None:
    door_seam.transport(NothingSent())
    with pytest.raises(CollectorRunError) as refused:
        collect(tmp_path / "config.json", tmp_path, {"enable_live": True, "url": REFUSED_URL})
    assert refused.value.debug_metadata["safe_failure_status"] == "web_door_refused"
    assert refused.value.debug_metadata["host_policy_entry"] == "npr-www"


def test_the_probe_never_sends_a_refused_host(door_seam: DoorSeam, tmp_path: Path) -> None:
    door_seam.transport(NothingSent())
    report, _code = run_source_candidate_probe(
        [REFUSED_URL], ledger_path=tmp_path / "ledger.json", feasibility_dir=tmp_path / "drafts"
    )
    (result,) = report["candidates"]
    assert (result["outcome"], result["reason_code"]) == ("reject", "web_door_refused")
    assert "npr-www" in result["reason"]


def test_a_redirect_from_an_allowed_page_into_a_refused_entry_is_refused_at_the_hop(
    door_seam: DoorSeam, tmp_path: Path
) -> None:
    allowed = "https://apps.npr.org/best-books/"
    transport = door_seam.transport(DoorTransport({allowed: Redirect(REFUSED_URL)}))
    with pytest.raises(CollectorRunError) as refused:
        fetch_agent_source_page(tmp_path / "config.json", tmp_path, {"name": "Redirected", "url": allowed})
    assert refused.value.debug_metadata["safe_failure_status"] == "web_door_refused"
    assert refused.value.debug_metadata["web_door_reason_code"] == "host_refused"
    # The first request was sent and counted; the hop into the refused entry was not.
    assert transport.requests == [allowed]
    counts = web_door.request_counts()
    assert counts["npr-apps"]["requests"] == 1
    assert "npr-www" not in counts


# ── The probe states its redirect rule ─────────────────────────────────────


def test_the_probes_head_and_get_follow_no_redirect_and_its_identity_page_follows_one(
    door_seam: DoorSeam, tmp_path: Path
) -> None:
    from tests.test_ranking_identity_and_paging import ROWS_URL

    elsewhere = "https://other.example.test/moved"
    transport = door_seam.transport(DoorTransport({ROWS_URL: Redirect(elsewhere)}, default="<html></html>"))
    report, _code = run_source_candidate_probe(
        [ROWS_URL], ledger_path=tmp_path / "ledger.json", feasibility_dir=tmp_path / "drafts"
    )
    (result,) = report["candidates"]
    assert result["reason_code"] == "head_redirect"
    # The HEAD's redirect reached the probe as its answer: no second request went to its target.
    assert transport.requests == [ROWS_URL]

    sender_requests: list[tuple[str, Any]] = []

    def recording_send(request: Any, **kwargs: Any) -> Any:
        sender_requests.append((request.get_method(), kwargs["redirects"]))
        raise web_door.HostRefused("example.test", "stop here")

    from autoscout import source_probe

    with mock.patch.object(web_door, "send", recording_send):
        sender = source_probe._ProbeSender()
        for follow in (False, True):
            with pytest.raises(web_door.WebDoorRefusal):
                sender.open(source_probe.Request(ROWS_URL), timeout=1, follow_redirects=follow)
    assert sender_requests == [("GET", web_door.NO_REDIRECTS), ("GET", web_door.FOLLOW_REDIRECTS)]


# ── Amazon Charts under the Amazon entry ──────────────────────────────────


@pytest.fixture
def amazon_site(door_seam: DoorSeam, pacing_clock: Any, monkeypatch: pytest.MonkeyPatch) -> DoorTransport:
    """Both Amazon Charts sources' pages, each request stamped with the pacing clock's time."""
    monkeypatch.setattr(list_page_run, "default_pause", moving_pause)
    pages = {
        us.LANDING_URL: us.LANDING_HTML,
        us.DATED_URL: us.CHART_HTML,
        de.LANDING_URL: de._landing_data()["html"],
        de.DATED_URL: de._page_data()["html"],
    }
    site = DoorTransport(pages)
    site.times = []  # type: ignore[attr-defined]
    site.on_request = lambda _url: site.times.append(pacing_clock())  # type: ignore[attr-defined]
    return door_seam.transport(site)


def _live(source: dict[str, Any], clock: Any, *, allowance: float | None = None) -> dict[str, Any]:
    live = {**source, "extraction_method": "agent-extraction-live", "timeout_seconds": 10}
    if allowance is not None:
        live[CAPTURE_DEADLINE_KEY] = CaptureDeadline.starting_at(
            clock(), allowance, clock, stage_expires_at=clock() + 1000
        )
    return live


def _fetch(source: dict[str, Any], reference: Any, tmp_path: Path) -> Any:
    return fetch_agent_source_page(tmp_path / "config.json", tmp_path, source, reference_date=reference)


def test_the_two_amazon_charts_sources_send_their_requests_the_amazon_delay_apart(
    amazon_site: DoorTransport, pacing_clock: Any, tmp_path: Path
) -> None:
    assert AMAZON_DELAY == 90
    us_source, de_source = us.source(), {**de.source(), "max_response_bytes": 1_500_000}
    for source, reference in ((us_source, us.WEEK_REFERENCE), (de_source, de.WEEK_REFERENCE)):
        allowance = capture_source_allowance_for(source, 10)
        _fetch(_live(source, pacing_clock, allowance=allowance), reference, tmp_path)

    assert amazon_site.requests == [us.LANDING_URL, us.DATED_URL, de.LANDING_URL, de.DATED_URL]
    times = amazon_site.times  # type: ignore[attr-defined]
    assert [later - earlier for earlier, later in pairwise(times)] == [AMAZON_DELAY] * 3


def test_the_scaled_allowance_lets_both_requests_of_one_source_finish_when_the_queue_is_free(
    amazon_site: DoorTransport, pacing_clock: Any, tmp_path: Path
) -> None:
    source = us.source()
    allowance = capture_source_allowance_for(source, 10)
    assert allowance == 10 + 10 + AMAZON_DELAY
    fetched, _debug = _fetch(_live(source, pacing_clock, allowance=allowance), us.WEEK_REFERENCE, tmp_path)
    assert fetched["source_page"] == us.DATED_URL


def test_an_amazon_charts_source_whose_wait_does_not_fit_its_allowance_fails_by_name_with_nothing_more_sent(
    amazon_site: DoorTransport, pacing_clock: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pauses = Pauses()
    monkeypatch.setattr(list_page_run, "default_pause", pauses.append)
    source = _live(us.source(), pacing_clock, allowance=20.0)
    with pytest.raises(CollectorRunError) as stopped:
        _fetch(source, us.WEEK_REFERENCE, tmp_path)
    assert stopped.value.debug_metadata["safe_failure_status"] == "host_wait_exceeds_allowance"
    assert stopped.value.debug_metadata["host_policy_entry"] == "amazon"
    assert amazon_site.requests == [us.LANDING_URL]
    # The wait was refused before any of it was paid.
    assert pauses == []

    run = source_run_record(source, "failed", str(stopped.value), 0, 0, 0, debug_metadata=stopped.value.debug_metadata)
    (note,) = source_problem_notes([run])
    assert note.reason == "очередь запросов к сайту не уложилась в отведённое время"


def test_on_a_development_machine_an_amazon_charts_source_fails_by_name_and_sends_nothing(
    door_seam: DoorSeam, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(cross_process_pacing.MACHINE_ROLE_ENV, cross_process_pacing.DEVELOPMENT)
    door_seam.transport(NothingSent())
    with pytest.raises(CollectorRunError) as refused:
        _fetch(_live(us.source(), host_pacing.clock), us.WEEK_REFERENCE, tmp_path)
    assert refused.value.debug_metadata["safe_failure_status"] == "web_door_refused"
    assert refused.value.debug_metadata["web_door_reason_code"] == "run_server_only"


# ── A host without an entry waits as before ───────────────────────────────


def test_a_source_on_a_host_without_an_entry_makes_the_same_requests_with_no_wait(
    door_seam: DoorSeam, pacing_clock: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Nonfiction.fr has had a Host Policy entry since #1395, so a host without one stands in for it.
    pauses = Pauses()
    monkeypatch.setattr(list_page_run, "default_pause", pauses.append)

    rss_url = "https://www.critiques.test/rss-critiques.xml"
    items = [f"https://www.critiques.test/article-{number}.html" for number in (1, 2)]
    rss = (
        "<rss><channel>"
        + "".join(
            f"<item><guid>g{number}</guid><link>{url}</link><title>t</title><pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate></item>"
            for number, url in enumerate(items)
        )
        + "</channel></rss>"
    )
    transport = door_seam.transport(DoorTransport({rss_url: rss}, default="<html><body></body></html>"))
    NonfictionFrCollector(variant="live").collect(
        tmp_path / "config.json",
        tmp_path,
        {
            "name": "Nonfiction.fr Critiques",
            "url": rss_url,
            "enable_live": True,
            "seen_guids_file": str(tmp_path / "seen.json"),
        },
        "2026-12-07",
    )
    assert transport.requests == [rss_url, *items]
    assert pauses == []


# ── A refused source is a named source problem in the weekly result ───────


def test_a_source_the_door_refused_is_named_among_the_source_problems(door_seam: DoorSeam, tmp_path: Path) -> None:
    door_seam.transport(NothingSent())
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    source = {
        "name": "A Refused List",
        "url": REFUSED_URL,
        "family": "media/curated list",
        "language": "en",
        "extraction_method": "agent-extraction-live",
        "enable_live": True,
        "extraction_backend": "fake",
        "fake_extraction_response": {"mentions": []},
    }
    result = SourceCollection(config_path, tmp_path / "run", "2026-12-07").collect([source])
    (run,) = result.source_runs
    assert run["status"] == "failed"
    assert run["debug_metadata"]["safe_failure_status"] == "web_door_refused"

    (note,) = source_problem_notes([run])
    assert note.source_name == "A Refused List"
    assert note.reason == "AutoScout не обращается к сайту по своим правилам доступа"


# ── The probe's identity page and its POST follow a redirect; its Kirkus listing follows none ──


def test_the_probes_identity_page_follows_a_redirect_on_its_own_host(door_seam: DoorSeam, tmp_path: Path) -> None:
    from tests import test_ranking_identity_and_paging as identity

    moved_to = f"{identity.IDENTITY_URL}?moved=1"
    pages = [identity._envelope(1, 15, False), identity._envelope(16, 11, True)]
    sent: list[tuple[str, str]] = []

    def site(request: Any, timeout: float, handlers: Any = ()) -> Any:
        sent.append((request.get_method(), request.full_url))
        if request.get_method() == "POST":
            return page_response(request.full_url, pages.pop(0), content_type="application/json")
        if request.full_url == identity.IDENTITY_URL:
            raise redirect(request.full_url, moved_to)
        return page_response(request.full_url, identity._identity_page())

    door_seam.transport(site)
    report, _code = run_source_candidate_probe(
        [identity.ROWS_URL],
        contract_families=["ranking-table"],
        contract_metadata=[dict(identity.BASE)],
        ledger_path=tmp_path / "ledger.json",
    )
    # The identity GET was followed to its target; the probe then judges the page it resolved to.
    assert sent[-2:] == [("GET", identity.IDENTITY_URL), ("GET", moved_to)]
    assert report["candidates"][0]["outcome"] == "reject"


def test_the_probes_post_follows_a_redirect_on_its_own_host(door_seam: DoorSeam, tmp_path: Path) -> None:
    from tests import test_ranking_request_post_route as post

    moved_to = f"{post.SOURCE_URL}?moved=1"
    sent: list[tuple[str, str]] = []

    def site(request: Any, timeout: float, handlers: Any = ()) -> Any:
        sent.append((request.get_method(), request.full_url))
        if request.full_url == post.SOURCE_URL:
            raise redirect(request.full_url, moved_to)
        return page_response(request.full_url, post._page())

    door_seam.transport(site)
    report, _code = run_source_candidate_probe(
        [post.SOURCE_URL], contract_metadata=[post.POST_DECLARATION], ledger_path=tmp_path / "ledger.json"
    )
    # The POST was followed to its target, which the probe judged as resolved elsewhere.
    assert [url for _method, url in sent] == [post.SOURCE_URL, moved_to]
    assert report["candidates"][0]["reason_code"] == "unrelated_redirect"


def test_the_rollover_check_names_a_refusal_of_the_web_door(door_seam: DoorSeam) -> None:
    from autoscout.annual_rollover_evidence import EvidenceRequest
    from autoscout.annual_rollover_evidence import live_page_fetcher

    door_seam.transport(NothingSent())
    observed = live_page_fetcher({"name": "Refused"})(EvidenceRequest("landing", REFUSED_URL))
    assert observed.status is None
    assert observed.error.startswith("refused by the Web Door: host_refused, Host Policy entry 'npr-www'")


# ── A refused detail or review page is that page's failure ────────────────


def _detail_site(door_seam: DoorSeam, refused_page: int) -> DoorTransport:
    from tests import test_issue_1005_capture_retry as retry

    pages: dict[str, Any] = {retry.detail_route_source()["url"]: retry.list_html(retry.DETAIL_ROWS)}
    for index in range(1, retry.DETAIL_ROWS + 1):
        pages[f"https://detail.test/books/{index}"] = retry.detail_html(index)
    pages[f"https://detail.test/books/{refused_page}"] = Redirect("https://www.aladin.co.kr/shop/book")
    return door_seam.transport(DoorTransport(pages))


@pytest.mark.parametrize("budget", [1, 0], ids=["within-the-failed-page-budget", "no-failed-page-budget"])
def test_a_detail_page_the_door_refuses_counts_against_the_failed_page_budget(
    door_seam: DoorSeam, tmp_path: Path, budget: int
) -> None:
    from datetime import date

    from tests import test_issue_1005_capture_retry as retry

    site = _detail_site(door_seam, refused_page=4)
    source = {**retry.detail_route_source(), "ranking_detail_max_failed_pages": budget}
    reference = date.fromisoformat(retry.RUN_DATE)
    if budget == 0:
        with pytest.raises(CollectorRunError) as refused:
            fetch_agent_source_page(tmp_path / "config.json", tmp_path, source, reference_date=reference)
        assert refused.value.debug_metadata["safe_failure_status"] == "web_door_refused"
        assert refused.value.debug_metadata["host_policy_entry"] == "aladin"
        assert "https://www.aladin.co.kr/shop/book" not in site.requests
        return
    page, debug = fetch_agent_source_page(tmp_path / "config.json", tmp_path, source, reference_date=reference)
    (skipped,) = page["detail_pages_skipped"]
    assert "refused by the Web Door" in skipped["reason"]
    assert debug["detail_page_count"] == retry.DETAIL_ROWS - 1
    assert "https://www.aladin.co.kr/shop/book" not in site.requests


def test_a_review_page_the_door_refuses_loses_its_item_and_the_feed_is_kept(
    door_seam: DoorSeam, tmp_path: Path
) -> None:
    rss_url = "https://www.nonfiction.fr/rss-critiques.xml"
    items = [f"https://www.nonfiction.fr/article-{number}.html" for number in (1, 2)]
    rss = (
        "<rss><channel>"
        + "".join(
            f"<item><guid>g{number}</guid><link>{url}</link><title>t</title>"
            "<pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate></item>"
            for number, url in enumerate(items)
        )
        + "</channel></rss>"
    )
    door_seam.transport(
        DoorTransport({rss_url: rss, items[0]: Redirect("https://www.aladin.co.kr/x")}, default="<html></html>")
    )
    result = NonfictionFrCollector(variant="live").collect(
        tmp_path / "config.json",
        tmp_path,
        {"name": "Nonfiction.fr", "url": rss_url, "enable_live": True, "seen_guids_file": str(tmp_path / "seen.json")},
        "2026-12-07",
    )
    reasons = [entry["reason"] for entry in result.debug_metadata["drop_reasons"]]
    assert "review_page_refused_by_web_door" in reasons


def test_a_review_page_that_fails_for_any_other_reason_fails_the_source_as_before(
    door_seam: DoorSeam, tmp_path: Path
) -> None:
    rss_url = "https://www.nonfiction.fr/rss-critiques.xml"
    item = "https://www.nonfiction.fr/article-1.html"
    rss = (
        f"<rss><channel><item><guid>g1</guid><link>{item}</link><title>t</title>"
        "<pubDate>Mon, 07 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>"
    )
    # The review page answers 404: no door refusal, so the item is not merely dropped.
    door_seam.transport(DoorTransport({rss_url: rss, item: None}))
    with pytest.raises(CollectorRunError):
        NonfictionFrCollector(variant="live").collect(
            tmp_path / "config.json",
            tmp_path,
            {
                "name": "Nonfiction.fr",
                "url": rss_url,
                "enable_live": True,
                "seen_guids_file": str(tmp_path / "seen.json"),
            },
            "2026-12-07",
        )

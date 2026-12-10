"""Issue #1306: an exact book list collected over a declared run of ?page=N pages.

The site, its pages, and every request are synthetic: the opener is a fake
and the delay between two requests is recorded instead of slept.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.error import HTTPError

import pytest

import autoscout.list_page_run as list_page_run
import autoscout.source_collectors as collectors
import autoscout.source_collectors.agent_mentions as agent_mentions
from autoscout import web_door
from autoscout.codex_recovery import CodexCliExtractionAgent
from autoscout.codex_recovery import ExtractionStatus
from autoscout.codex_recovery import list_page_batch_captures
from autoscout.config import validate_config
from autoscout.extraction_completeness import capture_listing_row_count
from autoscout.list_page_run import ListPageRun
from autoscout.list_page_run import captured_pages
from autoscout.list_page_run import validate_list_page_run_declaration
from autoscout.list_page_run import validate_onboarding_list_page_run
from autoscout.observed_extraction import validate_extraction_artifact
from autoscout.replay_fixtures import build_replay_fixture_pair
from autoscout.runtime_budget import CAPTURE_RUNTIME_BUDGET_SECONDS
from autoscout.runtime_budget import capture_runtime_budget_for
from autoscout.runtime_budget import capture_source_allowance_for
from autoscout.source_collection import prepare_codex_extraction_worklist
from autoscout.source_collectors import CollectorRunError
from autoscout.source_collectors import fetch_agent_source_page
from autoscout.source_collectors.agent_backends import RealAgentExtractionBackend
from autoscout.source_collectors.agent_mentions import agent_extraction_mentions_from_response
from autoscout.source_collectors.base import capture_live_response
from autoscout.source_collectors.codex_extraction import codex_extraction_collector_result
from autoscout.source_probe import run_source_candidate_probe
from tests.door_fakes import DoorSeam

BASE = "https://lists.example.test/best-of/2026/nonfiction/books/"
HOST = "https://lists.example.test"
HEADING = "Best Nonfiction Books of the Year"
RUN_DATE = "2026-12-03"
DELAY = 10


def _source(**overrides: Any) -> dict[str, Any]:
    source: dict[str, Any] = {
        "name": "Paged Best Nonfiction",
        "family": "media/curated list",
        "signal_family": "media/curated list",
        "url": BASE,
        "active": True,
        "access_status": "open",
        "check_frequency": "weekly",
        "language": "en",
        "metadata_exact_book_list": True,
        "expected_page_heading": HEADING,
        "expected_signal_strength": "major media list",
        "eligible_candidate_category": "adult nonfiction",
        "list_page_query_param": "page",
        "list_page_max_pages": 6,
        "list_page_request_delay_seconds": DELAY,
        "list_page_book_link_pattern": "^/book-reviews/",
    }
    source.update(overrides)
    return source


def _plain_source() -> dict[str, Any]:
    source = _source()
    for field in list_page_run.LIST_PAGE_RUN_FIELDS:
        source.pop(field)
    return source


SURNAMES = ["", "Abbott", "Barlow", "Carver", "Dorsey", "Ellison", "Fowler", "Garner", "Holloway", "Ingram"]


def _author(number: int) -> str:
    return f"Mara {SURNAMES[number]}"


def _book(number: int) -> tuple[str, str, str]:
    return (f"Book Number {number}", _author(number), f"{HOST}/book-reviews/author-{number}/book-{number}/")


def _page_html(numbers: list[int]) -> str:
    rows = "".join(
        f'<li class="card"><a href="/book-reviews/author-{number}/book-{number}/" class="card-text">'
        f"Book Number {number}</a>"
        f'<span class="author"> {_author(number)} </span></li>'
        for number in numbers
    )
    return (
        f"<html><head><title>{HEADING}</title></head><body><h1>{HEADING}</h1>"
        f'<ul class="list">{rows}</ul><a href="/best-of/2026/nonfiction/books/?page=2">Next</a></body></html>'
    )


PAGE_1 = [1, 2, 3]
PAGE_2 = [4, 5, 6]
PAGE_3 = [7, 8]


def _site(pages: dict[int, Any]) -> dict[str, Any]:
    """Map each requested URL to its page HTML or to a failure kind."""
    return {(BASE if number == 1 else f"{BASE}?page={number}"): page for number, page in pages.items()}


class _Response:
    def __init__(self, url: str, body: str) -> None:
        self._url = url
        self._body = body.encode("utf-8")
        self.headers: dict[str, str] = {}
        self.status = 200

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def geturl(self) -> str:
        return self._url

    def getheader(self, _name: str, _default: str = "") -> str:
        return ""

    def close(self) -> None:
        return None


class _Site:
    """A fake opener serving the synthetic pages and recording every request and pause.

    It is the Web Door's transport, which a page run's pages go through, and the
    package's ``urlopen``, which a page outside a run still opens with.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, pages: dict[int, Any]) -> None:
        self.pages = _site(pages)
        self.urls: list[str] = []
        self.methods: list[str] = []
        self.pauses: list[float] = []
        DoorSeam(monkeypatch).opener(self)
        monkeypatch.setattr(web_door, "transport", self)
        monkeypatch.setattr(list_page_run, "default_pause", self.pauses.append)

    def __call__(self, request: Any, timeout: float = 0.0, handlers: Any = ()) -> _Response:
        url = request.full_url
        self.urls.append(url)
        self.methods.append(request.get_method())
        page = self.pages.get(url, "")
        if page == "http_500":
            raise HTTPError(url, 500, "Server Error", {}, None)  # type: ignore[arg-type]
        if page == "http_403":
            raise HTTPError(url, 403, "Forbidden", {}, None)  # type: ignore[arg-type]
        return _Response(url, page)


def _fetch(source: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    return fetch_agent_source_page(Path("."), Path("."), source, reference_date=date(2026, 12, 3))


def _entry(number: int) -> dict[str, Any]:
    title, author, link = _book(number)
    return {
        "title": title,
        "primary_authors": [author],
        "source_url": BASE,
        "evidence_url": link,
        "signal_type": "media/curated list",
        "signal_strength": "major media list",
        "candidate_category": "adult nonfiction",
        "evidence_note": "Listed on the annual best nonfiction list.",
        "english_title": title,
        "search_translation": "Книга",
        "author_transliteration_note": "Автор",
    }


def _wrapped_site() -> dict[int, Any]:
    return {1: _page_html(PAGE_1), 2: _page_html(PAGE_2), 3: _page_html(PAGE_3), 4: _page_html(PAGE_1)}


# The live run --------------------------------------------------------------


def test_a_run_reads_every_page_and_ends_at_the_page_that_wraps_around(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site(monkeypatch, _wrapped_site())

    page_data, debug = _fetch(_source())

    assert site.urls == [BASE, f"{BASE}?page=2", f"{BASE}?page=3", f"{BASE}?page=4"]
    assert site.pauses == [DELAY, DELAY, DELAY]
    assert page_data["source_page"] == BASE
    assert page_data["html"] == _page_html(PAGE_1)
    assert page_data["list_pages"] == [
        {
            "page_number": 2,
            "source_page": f"{BASE}?page=2",
            "resolved_url": f"{BASE}?page=2",
            "html": _page_html(PAGE_2),
        },
        {
            "page_number": 3,
            "source_page": f"{BASE}?page=3",
            "resolved_url": f"{BASE}?page=3",
            "html": _page_html(PAGE_3),
        },
    ]
    assert debug["list_page_count"] == 3

    numbers = PAGE_1 + PAGE_2 + PAGE_3
    mentions, dropped = agent_extraction_mentions_from_response(
        page_data, {"mentions": [_entry(number) for number in numbers]}, _source(), RUN_DATE
    )
    assert dropped == []
    assert [mention["evidence_url"] for mention in mentions] == [_book(number)[2] for number in numbers]
    assert {mention["source_url"] for mention in mentions} == {BASE}


def test_each_row_is_grounded_against_the_page_that_lists_it(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    # A row whose evidence link no captured page carries is dropped with the usual reason.
    stray = {**_entry(4), "evidence_url": f"{HOST}/book-reviews/nobody/nothing/"}
    # A row whose author belongs to another book of the same page is not grounded.
    misattributed = {**_entry(5), "primary_authors": [_author(6)]}

    mentions, dropped = agent_extraction_mentions_from_response(
        page_data, {"mentions": [_entry(7), stray, misattributed]}, _source(), RUN_DATE
    )

    assert [mention["title"] for mention in mentions] == ["Book Number 7"]
    assert [drop["title"] for drop in dropped] == ["Book Number 4", "Book Number 5"]


def test_an_empty_page_ends_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site(monkeypatch, {1: _page_html(PAGE_1), 2: _page_html(PAGE_2), 3: _page_html([])})

    page_data, _debug = _fetch(_source())

    assert site.urls == [BASE, f"{BASE}?page=2", f"{BASE}?page=3"]
    assert [page["page_number"] for page in page_data["list_pages"]] == [2]


def test_reaching_the_cap_without_the_stop_page_fails_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site(monkeypatch, _wrapped_site())

    with pytest.raises(CollectorRunError) as raised:
        _fetch(_source(list_page_max_pages=3))

    assert "list_page_max_pages=3" in str(raised.value)
    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_cap"
    assert site.urls == [BASE, f"{BASE}?page=2", f"{BASE}?page=3"]


@pytest.mark.parametrize(("failure", "status"), [("http_500", "failed"), ("http_403", "skipped")])
def test_a_page_that_fails_fails_the_whole_source(monkeypatch: pytest.MonkeyPatch, failure: str, status: str) -> None:
    site = _Site(monkeypatch, {**_wrapped_site(), 2: failure})

    with pytest.raises(CollectorRunError) as raised:
        _fetch(_source())

    assert str(raised.value).startswith("List page 2 of the declared run failed")
    assert raised.value.status == status
    assert raised.value.debug_metadata["list_page_number"] == 2
    assert site.urls == [BASE, f"{BASE}?page=2"]


def test_a_page_that_repeats_an_earlier_page_out_of_order_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, {1: _page_html(PAGE_1), 2: _page_html(PAGE_2), 3: _page_html(PAGE_2)})

    with pytest.raises(CollectorRunError) as raised:
        _fetch(_source())

    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_repeated"
    assert "List page 3" in str(raised.value)


def test_a_second_page_that_does_not_page_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, {1: _page_html(PAGE_1), 2: _page_html(PAGE_1)})

    with pytest.raises(CollectorRunError) as raised:
        _fetch(_source())

    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_not_paged"


def test_a_page_without_the_configured_heading_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, {**_wrapped_site(), 3: _page_html(PAGE_3).replace(HEADING, "Something else")})

    with pytest.raises(CollectorRunError) as raised:
        _fetch(_source())

    assert str(raised.value).startswith("List page 3:")


GENERIC_ERROR_PAGE = "<html><head><title>Oops</title></head><body><h1>Something went wrong</h1></body></html>"


def test_a_stop_page_without_the_page_identity_fails_the_source(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 200 error page with no book link is not the end of the list.
    site = _Site(monkeypatch, {1: _page_html(PAGE_1), 2: _page_html(PAGE_2), 3: GENERIC_ERROR_PAGE})

    with pytest.raises(CollectorRunError) as raised:
        _fetch(_source())

    assert str(raised.value).startswith("List page 3:")
    assert raised.value.debug_metadata["safe_failure_status"] == "page_shape"
    assert raised.value.debug_metadata["list_page_number"] == 3
    assert site.urls == [BASE, f"{BASE}?page=2", f"{BASE}?page=3"]


OFF_SEASON_HEADING = "The Best Books of the Year Are Coming Soon"


def test_a_first_page_between_editions_skips_the_source_without_paging(monkeypatch: pytest.MonkeyPatch) -> None:
    off_season = f"<html><body><h1>{OFF_SEASON_HEADING}</h1><p>Check back in December.</p></body></html>"
    site = _Site(monkeypatch, {1: off_season, 2: _page_html(PAGE_2)})
    source = _source(
        between_editions_page_heading=OFF_SEASON_HEADING, between_editions_reason="the 2026 list is not out yet"
    )

    with pytest.raises(CollectorRunError) as raised:
        _fetch(source)

    assert raised.value.status == "skipped"
    assert raised.value.debug_metadata["safe_failure_status"] == "between_editions"
    assert str(raised.value) == "between editions: the 2026 list is not out yet"
    assert site.urls == [BASE]
    assert site.pauses == []


def test_a_source_without_the_declaration_reads_one_page(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site(monkeypatch, _wrapped_site())

    page_data, debug = _fetch(_plain_source())

    assert site.urls == [BASE]
    assert site.pauses == []
    assert "list_pages" not in page_data
    assert "list_page_count" not in debug


# Capture, replay and extraction --------------------------------------------


def _capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: dict[str, Any]) -> dict[str, Any]:
    _Site(monkeypatch, _wrapped_site())
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"run_date": RUN_DATE, "sources": [source]}), encoding="utf-8")
    output = tmp_path / "out"
    worklist = prepare_codex_extraction_worklist(config, output, RUN_DATE, live=True)
    assert [run["status"] for run in worklist.source_runs] == ["codex-captured"], worklist.source_runs
    (item,) = worklist.work_items
    return {"item": item, "capture": json.loads((output / item["capture_file"]).read_text(encoding="utf-8"))}


def test_the_capture_holds_every_page_of_the_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured = _capture(tmp_path, monkeypatch, _source())
    capture = captured["capture"]

    assert capture["source_page"] == BASE
    assert [(page["page_number"], page["source_page"]) for page in capture["list_pages"]] == [
        (2, f"{BASE}?page=2"),
        (3, f"{BASE}?page=3"),
    ]
    metadata = captured["item"]["source_metadata"]
    assert metadata["list_page_max_pages"] == 6
    assert capture_listing_row_count(captured["item"], capture) == len(PAGE_1 + PAGE_2 + PAGE_3)


def test_a_capture_without_the_declaration_has_no_list_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _capture(tmp_path, monkeypatch, _plain_source())["capture"]

    assert "list_pages" not in capture


def _replay(tmp_path: Path, page: dict[str, Any], entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    (tmp_path / "page.json").write_text(json.dumps(page), encoding="utf-8")
    (tmp_path / "extraction.json").write_text(json.dumps({"mentions": entries}), encoding="utf-8")
    source = {
        **_source(),
        "extraction_method": "codex-extraction-replay",
        "source_page_fixture_file": "page.json",
        "extraction_response_file": "extraction.json",
    }
    result = codex_extraction_collector_result(tmp_path / "config.json", tmp_path / "out", source, RUN_DATE)
    return result.mentions


def test_replay_of_the_captured_run_reproduces_the_live_mentions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _capture(tmp_path, monkeypatch, _source())["capture"]
    page_data, _debug = _fetch(_source())
    entries = [_entry(number) for number in PAGE_1 + PAGE_2 + PAGE_3]
    live, _dropped = agent_extraction_mentions_from_response(page_data, {"mentions": entries}, _source(), RUN_DATE)

    replayed = _replay(tmp_path, capture, entries)

    assert [(m["title"], m["evidence_url"], m["source_url"]) for m in replayed] == [
        (m["title"], m["evidence_url"], m["source_url"]) for m in live
    ]
    assert len(replayed) == 8


def test_a_declared_run_refuses_a_fixture_that_holds_only_its_first_page(tmp_path: Path) -> None:
    page = {"source_url": BASE, "source_page": BASE, "html": _page_html(PAGE_1)}

    with pytest.raises(CollectorRunError, match="holds only its first page"):
        _replay(tmp_path, page, [_entry(1)])


def test_a_live_agent_capture_keeps_every_page_and_replays_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    entries = [_entry(number) for number in PAGE_1 + PAGE_2 + PAGE_3]
    live, _dropped = agent_extraction_mentions_from_response(page_data, {"mentions": entries}, _source(), RUN_DATE)
    source = {**_source(), "capture_live_response_file": "live-capture.json"}

    capture_live_response(tmp_path / "config.json", tmp_path / "out", source, page_data, "agent-extraction-live")

    capture = json.loads((tmp_path / "out" / "live-capture.json").read_text(encoding="utf-8"))
    assert [page["source_page"] for page in capture["list_pages"]] == [f"{BASE}?page=2", f"{BASE}?page=3"]
    assert capture["list_page_run_end"] == {"stop_page": 4, "stop_kind": "wrap"}
    replayed = _replay(tmp_path, capture, entries)
    assert [(m["title"], m["evidence_url"]) for m in replayed] == [(m["title"], m["evidence_url"]) for m in live]
    assert len(replayed) == 8


def test_a_capture_that_lost_its_last_page_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    assert page_data["list_page_run_end"] == {"stop_page": 4, "stop_kind": "wrap"}
    cut = {**page_data, "list_pages": page_data["list_pages"][:-1]}
    unrecorded = {key: value for key, value in page_data.items() if key != "list_page_run_end"}

    with pytest.raises(list_page_run.ListPageRunError, match="holds list pages 1 to 2, but the run ended at page 4"):
        captured_pages(cut, _source())
    with pytest.raises(list_page_run.ListPageRunError, match="does not record how it ended"):
        captured_pages(unrecorded, _source())
    assert len(captured_pages(page_data, _source())) == 3


def test_an_empty_stop_page_is_recorded_as_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, {1: _page_html(PAGE_1), 2: _page_html(PAGE_2), 3: _page_html([])})

    page_data, _debug = _fetch(_source())

    assert page_data["list_page_run_end"] == {"stop_page": 3, "stop_kind": "empty"}


def test_a_list_page_capture_is_refused_for_a_source_without_the_declaration() -> None:
    page = {"source_page": BASE, "html": _page_html(PAGE_1), "list_pages": []}

    with pytest.raises(list_page_run.ListPageRunError):
        captured_pages(page, _plain_source())
    assert captured_pages({"source_page": BASE, "html": "x"}, _plain_source()) == [{"source_page": BASE, "html": "x"}]


SECTION = "The List"


def _sectioned_page_html(numbers: list[int], sidebar: list[int]) -> str:
    """A page whose entries sit in one headed section, beside a sidebar linking other books."""
    rows = "".join(
        f'<li><a href="/book-reviews/author-{number}/book-{number}/">Book Number {number}</a>'
        f"<span> {_author(number)} </span></li>"
        for number in numbers
    )
    aside = "".join(
        f'<p><a href="/book-reviews/author-{number}/book-{number}/">Book Number {number}</a> {_author(number)}</p>'
        for number in sidebar
    )
    return (
        f"<html><body><h1>{HEADING}</h1><section><h2>{SECTION}</h2><ul>{rows}</ul></section>"
        f"<aside><h3>Popular now</h3>{aside}</aside></body></html>"
    )


def test_a_row_is_grounded_on_the_page_its_batch_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # Book 4 is linked in page 1's sidebar but listed on page 2.
    _Site(
        monkeypatch,
        {
            1: _sectioned_page_html(PAGE_1, sidebar=[4]),
            2: _sectioned_page_html(PAGE_2, sidebar=[]),
            3: _sectioned_page_html([], sidebar=[]),
        },
    )
    source = _source(entry_section_heading=SECTION)
    page_data, _debug = _fetch(source)
    tagged = [{**_entry(number), "list_page_number": 1 if number in PAGE_1 else 2} for number in PAGE_1 + PAGE_2]
    untagged = [_entry(number) for number in PAGE_1 + PAGE_2]

    for entries in (tagged, untagged):
        mentions, dropped = agent_extraction_mentions_from_response(page_data, {"mentions": entries}, source, RUN_DATE)

        assert dropped == []
        assert [mention["evidence_url"] for mention in mentions] == [_book(n)[2] for n in PAGE_1 + PAGE_2]
        assert all("list_page_number" not in mention for mention in mentions)


def test_a_replayed_row_without_its_page_finds_its_page_by_the_runs_link_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Book 4 is listed on page 2 as ".../book-4/"; the replayed row names no page and drops the trailing slash.
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    row = {**_entry(4), "evidence_url": _book(4)[2].rstrip("/")}
    checked_on: list[str] = []
    page_mentions = agent_mentions._page_mentions_from_response

    def spy(page: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        checked_on.append(str(page.get("source_page", "")))
        return page_mentions(page, *args, **kwargs)

    monkeypatch.setattr(agent_mentions, "_page_mentions_from_response", spy)

    agent_extraction_mentions_from_response(page_data, {"mentions": [row]}, _source(), RUN_DATE)

    assert checked_on[0] == f"{BASE}?page=2"


def test_a_replayed_run_must_hold_its_pages_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    reordered = {**page_data, "list_pages": list(reversed(page_data["list_pages"]))}

    with pytest.raises(list_page_run.ListPageRunError, match="is not page 2"):
        captured_pages(reordered, _source())


def test_codex_extracts_one_page_per_call_and_merges_in_page_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_on_codex_cli: Any
) -> None:
    captured = _capture(tmp_path, monkeypatch, _source())
    capture_path = tmp_path / "out" / captured["item"]["capture_file"]
    item = {**captured["item"], "operation_id": "a" * 64}
    item["capture_sha256"] = hashlib.sha256(capture_path.read_bytes()).hexdigest()
    pages_seen: list[str] = []

    def fake_codex(command: Any, isolated: Path, response_path: Path, bounded_timeout: float) -> tuple[int, str]:
        batch = json.loads((isolated / "capture.json").read_text(encoding="utf-8"))
        assert "list_pages" not in batch
        pages_seen.append(batch["source_page"])
        run = ListPageRun.from_source(_source())
        assert run is not None
        links = run.book_links(batch["html"], batch["source_page"])
        numbers = [int(link.rstrip("/").rsplit("-", 1)[1]) for link in links]
        # Page 2 repeats the last book of page 1; the merge keeps the first.
        if batch["source_page"].endswith("page=2"):
            numbers = [3, *numbers]
        response_path.write_text(json.dumps({"entries": [_entry(number) for number in numbers]}), encoding="utf-8")
        return (0, "")

    artifact = tmp_path / "artifact.json"
    agent = CodexCliExtractionAgent(timeout_seconds=600.0)
    with mock.patch.object(CodexCliExtractionAgent, "_run_codex", side_effect=fake_codex):
        attempt = agent.extract_with_timeout(item, capture_path, artifact, timeout_seconds=600.0)

    assert attempt.status is ExtractionStatus.PRODUCED
    assert pages_seen == [BASE, f"{BASE}?page=2", f"{BASE}?page=3"]
    answer = json.loads(artifact.read_text(encoding="utf-8"))
    assert [entry["evidence_url"] for entry in answer["entries"]] == [_book(n)[2] for n in PAGE_1 + PAGE_2 + PAGE_3]
    assert validate_extraction_artifact(artifact, item, capture_path).valid


def test_a_page_the_model_answers_empty_fails_the_codex_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_on_codex_cli: Any
) -> None:
    captured = _capture(tmp_path, monkeypatch, _source())
    capture_path = tmp_path / "out" / captured["item"]["capture_file"]
    item = {**captured["item"], "operation_id": "a" * 64}
    item["capture_sha256"] = hashlib.sha256(capture_path.read_bytes()).hexdigest()

    def fake_codex(command: Any, isolated: Path, response_path: Path, bounded_timeout: float) -> tuple[int, str]:
        batch = json.loads((isolated / "capture.json").read_text(encoding="utf-8"))
        entries = [] if batch["source_page"].endswith("page=3") else [_entry(1)]
        response_path.write_text(json.dumps({"entries": entries, "empty_reason": "none"}), encoding="utf-8")
        return (0, "")

    artifact = tmp_path / "artifact.json"
    agent = CodexCliExtractionAgent(timeout_seconds=600.0)
    with mock.patch.object(CodexCliExtractionAgent, "_run_codex", side_effect=fake_codex):
        attempt = agent.extract_with_timeout(item, capture_path, artifact, timeout_seconds=600.0)

    assert attempt.status is ExtractionStatus.INVALID_OUTPUT
    assert not artifact.exists()


def test_the_batch_captures_keep_one_page_each(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())

    batches = [json.loads(raw) for raw in list_page_batch_captures(json.dumps(page_data).encode(), _source())]

    assert [(batch["source_page"], batch["html"]) for batch in batches] == [
        (BASE, _page_html(PAGE_1)),
        (f"{BASE}?page=2", _page_html(PAGE_2)),
        (f"{BASE}?page=3", _page_html(PAGE_3)),
    ]


class _Transport:
    def __init__(self) -> None:
        self.pages: list[str] = []

    def extract(self, *, page_data: dict[str, Any], **_kwargs: Any) -> tuple[Any, dict[str, Any]]:
        self.pages.append(str(page_data["source_page"]))
        run = ListPageRun.from_source(_source())
        assert run is not None
        links = run.book_links(str(page_data["html"]), str(page_data["source_page"]))
        numbers = [int(link.rstrip("/").rsplit("-", 1)[1]) for link in links]
        return {"mentions": [_entry(number) for number in numbers]}, {}


def test_the_model_backend_reads_one_page_per_call(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    monkeypatch.setenv("LIST_PAGE_TEST_KEY", "secret")
    transport = _Transport()
    backend = RealAgentExtractionBackend(transport=transport)
    source = {**_source(), "enable_real_backend": True, "credential_env": "LIST_PAGE_TEST_KEY"}

    data, debug = backend.extract(Path("."), source, page_data)

    assert transport.pages == [BASE, f"{BASE}?page=2", f"{BASE}?page=3"]
    assert debug["model_request_count"] == 3
    assert [entry["evidence_url"] for entry in data["mentions"]] == [_book(n)[2] for n in PAGE_1 + PAGE_2 + PAGE_3]
    assert [entry["list_page_number"] for entry in data["mentions"]] == [1, 1, 1, 2, 2, 2, 3, 3]


class _EmptyPageTransport(_Transport):
    def extract(self, *, page_data: dict[str, Any], **kwargs: Any) -> tuple[Any, dict[str, Any]]:
        data, debug = super().extract(page_data=page_data, **kwargs)
        return ({"mentions": []} if str(page_data["source_page"]).endswith("page=2") else data), debug


def test_the_model_backend_refuses_an_empty_answer_for_a_retained_page(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    monkeypatch.setenv("LIST_PAGE_TEST_KEY", "secret")
    backend = RealAgentExtractionBackend(transport=_EmptyPageTransport())
    source = {**_source(), "enable_real_backend": True, "credential_env": "LIST_PAGE_TEST_KEY"}

    with pytest.raises(CollectorRunError, match="no mentions for list page 2") as raised:
        backend.extract(Path("."), source, page_data)

    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_extraction_empty"


def test_the_model_backend_refuses_a_page_its_input_bound_would_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    monkeypatch.setenv("LIST_PAGE_TEST_KEY", "secret")
    backend = RealAgentExtractionBackend(transport=_Transport())
    source = {
        **_source(),
        "enable_real_backend": True,
        "credential_env": "LIST_PAGE_TEST_KEY",
        "max_model_input_chars": 40,
    }

    with pytest.raises(CollectorRunError, match="List page 1 exceeds max_model_input_chars=40|list page 1 exceeds"):
        backend.extract(Path("."), source, page_data)


# The probe -----------------------------------------------------------------


def test_the_probe_captures_every_page_the_declared_delay_apart(
    door_seam: DoorSeam, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site(monkeypatch, _wrapped_site())
    metadata = {
        "list_page_query_param": "page",
        "list_page_max_pages": 6,
        "list_page_request_delay_seconds": DELAY,
        "list_page_book_link_pattern": "^/book-reviews/",
    }

    door_seam.opener(site)
    report, _code = run_source_candidate_probe(
        [BASE],
        ["Paged Best Nonfiction"],
        ["media/curated list"],
        contract_metadata=[metadata],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )

    (result,) = report["candidates"]
    assert result["outcome"] == "accept"
    assert site.methods == ["HEAD", "GET", "GET", "GET", "GET"]
    assert site.pauses == [DELAY, DELAY, DELAY, DELAY]
    (capture_file,) = (tmp_path / "captures").iterdir()
    capture = json.loads(capture_file.read_text(encoding="utf-8"))
    assert [page["source_page"] for page in capture["list_pages"]] == [f"{BASE}?page=2", f"{BASE}?page=3"]
    assert capture["contract_metadata"]["list_page_max_pages"] == 6


def test_the_probe_refuses_a_run_that_does_not_end(
    door_seam: DoorSeam, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site(monkeypatch, _wrapped_site())
    metadata = {
        "list_page_query_param": "page",
        "list_page_max_pages": 3,
        "list_page_request_delay_seconds": DELAY,
        "list_page_book_link_pattern": "^/book-reviews/",
    }

    door_seam.opener(site)
    report, _code = run_source_candidate_probe(
        [BASE],
        ["Paged Best Nonfiction"],
        ["media/curated list"],
        contract_metadata=[metadata],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )

    (result,) = report["candidates"]
    assert result["outcome"] == "reject"
    assert result["reason_code"] == "list_page_cap"
    assert not (tmp_path / "captures").exists() or not list((tmp_path / "captures").iterdir())


def _probe_report(tmp_path: Path, site: Any) -> dict[str, Any]:
    metadata = {
        "list_page_query_param": "page",
        "list_page_max_pages": 6,
        "list_page_request_delay_seconds": DELAY,
        "list_page_book_link_pattern": "^/book-reviews/",
    }
    with pytest.MonkeyPatch.context() as patch:
        DoorSeam(patch).opener(site)
        report, _code = run_source_candidate_probe(
            [BASE],
            ["Paged Best Nonfiction"],
            ["media/curated list"],
            contract_metadata=[metadata],
            keep_captures=tmp_path / "captures",
            ledger_path=tmp_path / "ledger.json",
            feasibility_dir=tmp_path / "drafts",
        )
    (result,) = report["candidates"]
    return dict(result)


def test_the_probe_refuses_a_stop_page_without_the_page_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _Site(monkeypatch, {1: _page_html(PAGE_1), 2: _page_html(PAGE_2), 3: GENERIC_ERROR_PAGE})

    result = _probe_report(tmp_path, site)

    assert result["outcome"] == "reject"
    assert result["reason_code"] == "list_page_identity"
    assert result["reason"].startswith("List page 3:")


def test_the_probe_reports_a_refusal_on_a_later_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site(monkeypatch, {**_wrapped_site(), 2: "http_403"})

    result = _probe_report(tmp_path, site)

    assert result["outcome"] == "reject"
    assert result["reason_code"] == "list_page_fetch"
    assert result["list_page_failure"] == {"page_number": 2, "status": 403}
    assert result["client_refusal"]["refused_on_first_request"] is False
    assert "hint" not in result["client_refusal"]
    ledger = (tmp_path / "ledger.json").read_text(encoding="utf-8")
    assert "client_refusal" not in ledger
    assert "list_page_failure" not in ledger


# Validation and the runtime budget -----------------------------------------


@pytest.mark.parametrize(
    ("overrides", "removed", "reason"),
    [
        ({}, "list_page_request_delay_seconds", "is missing: list_page_request_delay_seconds"),
        ({"list_page_max_pages": 21}, None, "must not exceed 20"),
        ({"list_page_max_pages": 2}, None, "at least 3"),
        ({"list_page_request_delay_seconds": 0}, None, "at least 1"),
        ({"list_page_request_delay_seconds": 61}, None, "must not exceed 60"),
        ({"list_page_query_param": "page number"}, None, "one query parameter name"),
        ({"list_page_book_link_pattern": "("}, None, "is malformed"),
        ({"list_page_max_pages": 20, "list_page_request_delay_seconds": 30}, None, "runtime budget allows at most 600"),
        ({"page_category_allowlist": ["Biography"]}, None, "cannot be combined with page_category_allowlist"),
        ({"contract_family": "ranking-table"}, None, "only to an exact-book-list source, not ranking-table"),
        ({"contract_family": "kirkus-coming-soon"}, None, "not kirkus-coming-soon"),
        ({"contract_family": "award-list"}, None, "not award-list"),
        ({"metadata_exact_book_list": False}, None, "not generic"),
        ({"url": f"{BASE}?page=3"}, None, "must not carry the 'page' query parameter"),
        ({"url": f"{BASE}?sort=title&page="}, None, "must not carry the 'page' query parameter"),
    ],
)
def test_validation_refuses_an_unusable_declaration(
    overrides: dict[str, Any], removed: str | None, reason: str
) -> None:
    source = _source(**overrides)
    if removed:
        source.pop(removed)

    assert reason in validate_list_page_run_declaration(source)
    assert any(reason in error for error in validate_config({"run_date": RUN_DATE, "sources": [source]}))


def test_validation_accepts_the_kirkus_shaped_declaration() -> None:
    source = _source(list_page_max_pages=14, list_page_request_delay_seconds=10)

    assert validate_list_page_run_declaration(source) == ""
    assert validate_config({"run_date": RUN_DATE, "sources": [source]}) == []
    assert validate_list_page_run_declaration(_plain_source()) == ""


def test_onboarding_treats_a_source_without_a_family_as_an_exact_list() -> None:
    values = {key: value for key, value in _source().items() if key != "metadata_exact_book_list"}

    assert validate_onboarding_list_page_run(values) == ""
    assert "not ranking-table" in validate_onboarding_list_page_run({**values, "contract_family": "ranking-table"})


def test_the_runtime_budget_pays_for_every_page_and_every_delay() -> None:
    source = _source(list_page_max_pages=14, list_page_request_delay_seconds=10)

    assert capture_source_allowance_for(source, 10.0) == 10.0 + 13 * 10.0 + 13 * 10.0
    assert capture_runtime_budget_for([source]) == CAPTURE_RUNTIME_BUDGET_SECONDS + 13 * 10 + 13 * 10
    assert capture_source_allowance_for(_plain_source(), 10.0) == 10.0
    assert capture_runtime_budget_for([_plain_source()]) == CAPTURE_RUNTIME_BUDGET_SECONDS


def _probe_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pages: dict[int, Any] | None = None
) -> dict[str, Any]:
    site = _Site(monkeypatch, pages if pages is not None else _wrapped_site())
    metadata = {
        "list_page_query_param": "page",
        "list_page_max_pages": 6,
        "list_page_request_delay_seconds": DELAY,
        "list_page_book_link_pattern": "^/book-reviews/",
    }
    DoorSeam(monkeypatch).opener(site)
    run_source_candidate_probe(
        [BASE],
        ["Paged Best Nonfiction"],
        ["media/curated list"],
        contract_metadata=[metadata],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    (capture_file,) = (tmp_path / "captures").iterdir()
    return json.loads(capture_file.read_text(encoding="utf-8"))


def _fixture_pair(evidence: dict[str, Any]) -> Any:
    helpers = {
        "version": 1,
        "source_url": BASE,
        "language": "en",
        "entries": [
            {
                "title": _book(number)[0],
                "author": _book(number)[1],
                "evidence_url": _book(number)[2],
                "english_title": _book(number)[0],
                "search_translation": "Книга",
                "author_transliteration_note": "Автор",
            }
            for number in PAGE_1
        ],
    }
    return build_replay_fixture_pair(
        BASE,
        "paged-best-nonfiction",
        evidence,
        signal_strength="major media list",
        candidate_category="adult nonfiction",
        contract_metadata=evidence["contract_metadata"],
        helper_metadata=helpers,
    )


def test_the_replay_fixture_keeps_every_page_the_probe_captured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = _probe_capture(tmp_path, monkeypatch)

    pair = _fixture_pair(evidence)

    assert [(page["page_number"], page["source_page"]) for page in pair.page["list_pages"]] == [
        (2, f"{BASE}?page=2"),
        (3, f"{BASE}?page=3"),
    ]
    assert [page["html"] for page in captured_pages(pair.page, _source())][1:] == [
        page["html"] for page in pair.page["list_pages"]
    ]
    (tmp_path / "page.json").write_bytes(pair.page_bytes)
    (tmp_path / "extraction.json").write_bytes(pair.extraction_bytes)
    source = {
        **_source(),
        "extraction_method": "codex-extraction-replay",
        "source_page_fixture_file": "page.json",
        "extraction_response_file": "extraction.json",
    }
    replayed = codex_extraction_collector_result(tmp_path / "config.json", tmp_path / "out", source, RUN_DATE).mentions
    assert [mention["evidence_url"] for mention in replayed] == [_book(number)[2] for number in PAGE_1]


# Review findings on PR #1310 -------------------------------------------------


def _codex_item(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], Path]:
    captured = _capture(tmp_path, monkeypatch, _source())
    capture_path = tmp_path / "out" / captured["item"]["capture_file"]
    item = {**captured["item"], "operation_id": "a" * 64}
    item["capture_sha256"] = hashlib.sha256(capture_path.read_bytes()).hexdigest()
    return item, capture_path


def _page_numbers(batch: dict[str, Any]) -> list[int]:
    run = ListPageRun.from_source(_source())
    assert run is not None
    links = run.book_links(str(batch["html"]), str(batch["source_page"]))
    return [int(link.rstrip("/").rsplit("-", 1)[1]) for link in links]


def test_codex_retries_a_page_whose_only_row_repeats_an_earlier_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_on_codex_cli: Any
) -> None:
    item, capture_path = _codex_item(tmp_path, monkeypatch)

    def fake_codex(command: Any, isolated: Path, response_path: Path, bounded_timeout: float) -> tuple[int, str]:
        batch = json.loads((isolated / "capture.json").read_text(encoding="utf-8"))
        # Page 3 answers with a book of page 1 only; the merge keeps page 1's row.
        numbers = [1] if batch["source_page"].endswith("page=3") else _page_numbers(batch)
        response_path.write_text(json.dumps({"entries": [_entry(number) for number in numbers]}), encoding="utf-8")
        return (0, "")

    artifact = tmp_path / "artifact.json"
    agent = CodexCliExtractionAgent(timeout_seconds=600.0)
    with mock.patch.object(CodexCliExtractionAgent, "_run_codex", side_effect=fake_codex):
        attempt = agent.extract_with_timeout(item, capture_path, artifact, timeout_seconds=600.0)

    assert attempt.status is ExtractionStatus.INVALID_OUTPUT
    assert attempt.retryable is True
    assert attempt.diagnostic == "list_page_without_grounded_book"
    assert not artifact.exists()


def test_codex_writes_the_configured_url_on_every_row_of_the_merge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_on_codex_cli: Any
) -> None:
    item, capture_path = _codex_item(tmp_path, monkeypatch)

    def fake_codex(command: Any, isolated: Path, response_path: Path, bounded_timeout: float) -> tuple[int, str]:
        batch = json.loads((isolated / "capture.json").read_text(encoding="utf-8"))
        entries = [{**_entry(number), "source_url": batch["source_page"]} for number in _page_numbers(batch)]
        response_path.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        return (0, "")

    artifact = tmp_path / "artifact.json"
    agent = CodexCliExtractionAgent(timeout_seconds=600.0)
    with mock.patch.object(CodexCliExtractionAgent, "_run_codex", side_effect=fake_codex):
        attempt = agent.extract_with_timeout(item, capture_path, artifact, timeout_seconds=600.0)

    assert attempt.status is ExtractionStatus.PRODUCED
    answer = json.loads(artifact.read_text(encoding="utf-8"))
    assert {entry["source_url"] for entry in answer["entries"]} == {BASE}


class _RepeatingTransport(_Transport):
    """Answers page 3 with a book of page 1 only."""

    def extract(self, *, page_data: dict[str, Any], **kwargs: Any) -> tuple[Any, dict[str, Any]]:
        data, debug = super().extract(page_data=page_data, **kwargs)
        if str(page_data["source_page"]).endswith("page=3"):
            return {"mentions": [_entry(1)]}, debug
        return data, debug


class _ShortTransport(_Transport):
    """Leaves out the last book of page 3."""

    def extract(self, *, page_data: dict[str, Any], **kwargs: Any) -> tuple[Any, dict[str, Any]]:
        data, debug = super().extract(page_data=page_data, **kwargs)
        return {"mentions": [entry for entry in data["mentions"] if entry["title"] != "Book Number 8"]}, debug


def _live_collect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport: _Transport) -> Any:
    from autoscout.source_collectors.agent_extraction import AgentExtractionCollector

    _Site(monkeypatch, _wrapped_site())
    monkeypatch.setenv("LIST_PAGE_TEST_KEY", "secret")
    monkeypatch.setattr(collectors, "REAL_AGENT_EXTRACTION_TRANSPORT", transport)
    source = {
        **_source(),
        "extraction_method": "agent-extraction-live",
        "enable_live": True,
        "extraction_backend": "real",
        "enable_real_backend": True,
        "credential_env": "LIST_PAGE_TEST_KEY",
    }
    return AgentExtractionCollector(variant="live").collect(
        tmp_path / "config.json", tmp_path / "out", source, RUN_DATE
    )


def test_the_live_model_backend_fails_a_page_whose_only_row_repeats_an_earlier_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(CollectorRunError, match="List page 3 of the declared run yielded no grounded book") as raised:
        _live_collect(tmp_path, monkeypatch, _RepeatingTransport())

    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_without_grounded_book"
    assert raised.value.debug_metadata["list_pages_without_book"] == [3]


def test_a_run_short_of_its_listed_books_is_reported_as_incomplete_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from autoscout.source_page_identity import incomplete_coverage_from_run

    result = _live_collect(tmp_path, monkeypatch, _ShortTransport())

    assert len(result.mentions) == 7
    assert result.debug_metadata["incomplete_ranking"] is True
    assert result.debug_metadata["incomplete_ranking_warning"] == (
        "incomplete collection: 1 of the 8 books the list pages link yielded no grounded mention"
    )
    run = {"source_name": _source()["name"], "status": "collected", "debug_metadata": result.debug_metadata}
    assert incomplete_coverage_from_run(run) == {
        "source_name": _source()["name"],
        "observed_rows": 7,
        "expected_rows": 8,
    }


def test_a_complete_run_reports_no_shortfall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _live_collect(tmp_path, monkeypatch, _Transport())

    assert len(result.mentions) == 8
    assert "incomplete_ranking" not in result.debug_metadata


def test_a_replayed_artifact_without_a_page_reports_the_shortfall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _capture(tmp_path, monkeypatch, _source())["capture"]
    (tmp_path / "page.json").write_text(json.dumps(capture), encoding="utf-8")
    entries = [_entry(number) for number in PAGE_1 + PAGE_2]
    (tmp_path / "extraction.json").write_text(json.dumps({"mentions": entries}), encoding="utf-8")
    source = {
        **_source(),
        "extraction_method": "codex-extraction-replay",
        "source_page_fixture_file": "page.json",
        "extraction_response_file": "extraction.json",
    }

    result = codex_extraction_collector_result(tmp_path / "config.json", tmp_path / "out", source, RUN_DATE)

    assert len(result.mentions) == 6
    assert result.debug_metadata["raw_row_count"] == 6
    assert result.debug_metadata["expected_raw_row_count"] == 8


def test_a_sidebar_outside_the_entry_section_does_not_end_the_run_as_a_repeat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every page links book 1 in its sidebar; the final page's section lists nothing.
    _Site(
        monkeypatch,
        {
            1: _sectioned_page_html(PAGE_1, sidebar=[1]),
            2: _sectioned_page_html(PAGE_2, sidebar=[1]),
            3: _sectioned_page_html([], sidebar=[1]),
        },
    )
    source = _source(entry_section_heading=SECTION)

    page_data, _debug = _fetch(source)

    assert page_data["list_page_run_end"] == {"stop_page": 3, "stop_kind": "empty"}
    item = {"source_url": BASE, "source_metadata": source}
    assert capture_listing_row_count(item, page_data) == len(PAGE_1 + PAGE_2)


def test_a_first_page_that_resolves_to_a_numbered_page_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site(monkeypatch, _wrapped_site())

    def redirected(request: Any, timeout: float = 0.0, handlers: Any = ()) -> _Response:
        response = _Site.__call__(site, request, timeout)
        if request.full_url == BASE:
            return _Response(f"{BASE}?page=2", _page_html(PAGE_1))
        return response

    monkeypatch.setattr(web_door, "transport", redirected)

    with pytest.raises(CollectorRunError) as raised:
        _fetch(_source())

    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_wrong_target"
    assert "List page 1" in str(raised.value)


def _captured_run(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    _Site(monkeypatch, _wrapped_site())
    page_data, _debug = _fetch(_source())
    return page_data


def test_a_replayed_run_refuses_another_lists_page_under_a_page_url(monkeypatch: pytest.MonkeyPatch) -> None:
    page_data = _captured_run(monkeypatch)
    other = _page_html(PAGE_2).replace(HEADING, "Best Fiction Books of the Year")
    swapped = {**page_data, "list_pages": [{**page_data["list_pages"][0], "html": other}, page_data["list_pages"][1]]}

    with pytest.raises(list_page_run.ListPageRunError, match="captured list page 2") as raised:
        captured_pages(swapped, _source())

    assert raised.value.reason_code == "list_page_identity"


def test_a_replayed_run_refuses_a_first_page_that_is_not_the_configured_url(monkeypatch: pytest.MonkeyPatch) -> None:
    page_data = _captured_run(monkeypatch)

    with pytest.raises(list_page_run.ListPageRunError, match="page 1 is not the configured source URL"):
        captured_pages({**page_data, "source_page": f"{BASE}?sort=title"}, _source())
    with pytest.raises(list_page_run.ListPageRunError, match="page 1 resolved to a different target"):
        captured_pages({**page_data, "resolved_url": f"{BASE}?page=2"}, _source())


def test_a_replayed_run_refuses_a_page_that_resolved_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    page_data = _captured_run(monkeypatch)
    moved = {**page_data["list_pages"][0], "resolved_url": f"{BASE}?page=3"}

    with pytest.raises(list_page_run.ListPageRunError, match="page 2 resolved to a different target"):
        captured_pages({**page_data, "list_pages": [moved, page_data["list_pages"][1]]}, _source())


@pytest.mark.parametrize(
    "family",
    [{"metadata_exact_book_list": True}, {"metadata_exact_book_list": None, "contract_family": "exact-book-list"}],
)
@pytest.mark.parametrize("heading", [None, "", "   "])
def test_a_page_run_needs_an_expected_page_heading(family: dict[str, Any], heading: str | None) -> None:
    source = _source(**family)
    if source["metadata_exact_book_list"] is None:
        source.pop("metadata_exact_book_list")
    if heading is None:
        source.pop("expected_page_heading")
    else:
        source["expected_page_heading"] = heading

    assert "needs a nonblank expected_page_heading" in validate_list_page_run_declaration(source)
    assert validate_list_page_run_declaration({**source, "expected_page_heading": HEADING}) == ""


@pytest.mark.parametrize("family", ["kirkus-coming-soon", "perlentaucher-daily-digest", "ipc-top40-csv"])
def test_the_probe_refuses_page_run_flags_on_another_family_before_any_request(
    door_seam: DoorSeam,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    family: str,
) -> None:
    from autoscout.source_probe import probe_source_candidates

    site = _Site(monkeypatch, _wrapped_site())
    metadata = {
        "list_page_query_param": "page",
        "list_page_max_pages": 6,
        "list_page_request_delay_seconds": DELAY,
        "list_page_book_link_pattern": "^/book-reviews/",
    }

    door_seam.opener(site)
    code = probe_source_candidates(
        [BASE],
        ["Paged Best Nonfiction"],
        ["media/curated list"],
        contract_families=[family],
        contract_metadata=[metadata],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )

    assert code == 2
    assert f"applies only to an exact-book-list source, not {family}" in capsys.readouterr().out
    assert site.urls == []
    assert site.pauses == []
    assert not (tmp_path / "ledger.json").exists()


def _onboarding_options() -> dict[str, Any]:
    return {
        "source_name": "Paged Best Nonfiction",
        "url": BASE,
        "family": "media/curated list",
        "access_status": "open",
        "check_frequency": "weekly",
        "language": "en",
        "country": "US",
        "market": "US",
        "expected_category": "adult nonfiction",
        "signal_family": "media/curated list",
        "refresh_cadence": "weekly",
        "url_stability": "stable",
        "extraction_notes": "Exact book list over numbered pages.",
        "expected_page_heading": HEADING,
        "expected_signal_strength": "major media list",
        "eligible_candidate_category": "adult nonfiction",
        "lifecycle_note": "Synthetic paged list.",
        "notes": "Synthetic paged list.",
        "list_page_query_param": "page",
        "list_page_max_pages": 6,
        "list_page_request_delay_seconds": DELAY,
        "list_page_book_link_pattern": "^/book-reviews/",
    }


def test_the_onboarding_preview_refuses_page_run_flags_on_single_page_evidence(
    door_seam: DoorSeam, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from autoscout.source_feasibility import evaluate_source_feasibility
    from autoscout.source_onboarding_flow import failure_report
    from autoscout.source_onboarding_policy import SourceOnboardingError
    from autoscout.source_onboarding_policy import build_metadata

    site = _Site(monkeypatch, _wrapped_site())
    door_seam.opener(site)
    run_source_candidate_probe(
        [BASE],
        ["Paged Best Nonfiction"],
        ["media/curated list"],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    (capture_file,) = (tmp_path / "captures").iterdir()
    single_page = json.loads(capture_file.read_text(encoding="utf-8"))
    verdict = evaluate_source_feasibility({**_onboarding_options(), "url": BASE}, single_page)
    assert verdict.accepted, verdict.reason

    with pytest.raises(SourceOnboardingError) as raised:
        build_metadata(_onboarding_options(), single_page, verdict)

    assert raised.value.reason_code == "list_page_run_evidence_incomplete"
    assert "holds only its first page" in raised.value.message
    report, code = failure_report([], raised.value.stage, raised.value.reason_code, raised.value.message)
    assert code == 1
    assert report["next_action_code"] == "reprobe_list_page_run"
    assert "--list-page-*" in report["next_action"]


def test_the_onboarding_preview_accepts_evidence_that_holds_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from autoscout.source_feasibility import evaluate_source_feasibility
    from autoscout.source_onboarding_policy import build_metadata

    evidence = _probe_capture(tmp_path, monkeypatch)
    verdict = evaluate_source_feasibility({**_onboarding_options(), "url": BASE}, evidence)
    assert verdict.accepted, verdict.reason

    values = build_metadata(_onboarding_options(), evidence, verdict)

    assert values["list_page_max_pages"] == 6


def test_a_mention_naming_its_numbered_page_carries_the_configured_url(monkeypatch: pytest.MonkeyPatch) -> None:
    page_data = _captured_run(monkeypatch)
    on_page_2 = {**_entry(4), "source_url": f"{BASE}?page=2"}
    elsewhere = {**_entry(5), "source_url": f"{BASE}?page=2&sort=title"}
    beyond_the_run = {**_entry(6), "source_url": f"{BASE}?page=9"}

    mentions, dropped = agent_extraction_mentions_from_response(
        page_data, {"mentions": [on_page_2, elsewhere, beyond_the_run, _entry(7)]}, _source(), RUN_DATE
    )

    assert [(mention["title"], mention["source_url"]) for mention in mentions] == [
        ("Book Number 4", BASE),
        ("Book Number 7", BASE),
    ]
    assert [(drop["title"], drop["reason"]) for drop in dropped] == [
        ("Book Number 5", "exact book list source_url is not the configured source page"),
        ("Book Number 6", "exact book list source_url is not the configured source page"),
    ]


# Third review round on PR #1310 ----------------------------------------------

REVIEW_PROSE = "A luminous, unsparing account of grief that lingers long after the last page."


def test_the_replay_fixture_keeps_no_prose_of_a_later_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reviewed = _page_html(PAGE_2).replace(
        "</ul>", f'</ul><p class="review">{REVIEW_PROSE}</p><div class="promo">Subscribe to our newsletter</div>'
    )
    reviewed = reviewed.replace(f"{_author(5)} </span>", f'{_author(5)} </span><p class="blurb">{REVIEW_PROSE}</p>')
    evidence = _probe_capture(tmp_path, monkeypatch, {**_wrapped_site(), 2: reviewed})
    assert REVIEW_PROSE in json.dumps(evidence)

    pair = _fixture_pair(evidence)

    fixture_text = pair.page_bytes.decode("utf-8")
    assert REVIEW_PROSE not in fixture_text
    assert "newsletter" not in fixture_text
    pages = captured_pages(pair.page, _source())
    run = ListPageRun.from_source(_source())
    assert run is not None
    assert [run.book_links(page["html"], page["source_page"]) for page in pages[1:]] == [
        tuple(_book(number)[2] for number in PAGE_2),
        tuple(_book(number)[2] for number in PAGE_3),
    ]
    (tmp_path / "page.json").write_bytes(pair.page_bytes)
    (tmp_path / "extraction.json").write_bytes(pair.extraction_bytes)
    source = {
        **_source(),
        "extraction_method": "codex-extraction-replay",
        "source_page_fixture_file": "page.json",
        "extraction_response_file": "extraction.json",
    }
    replayed = codex_extraction_collector_result(tmp_path / "config.json", tmp_path / "out", source, RUN_DATE).mentions
    assert [mention["evidence_url"] for mention in replayed] == [_book(number)[2] for number in PAGE_1]


def test_the_scaffold_keeps_the_visible_title_selector_of_a_page_run() -> None:
    from autoscout.source_page_identity import validate_page_shape
    from autoscout.source_scaffold import _source_entry
    from autoscout.source_scaffold import normalize_operator_metadata

    options = {
        **_onboarding_options(),
        "lifecycle_note": "Probation for #1306; reversible.",
        "visible_title_selector": ".list-title",
    }
    entry = _source_entry(normalize_operator_metadata(options))

    assert entry["visible_title_selector"] == ".list-title"
    # A page that names the list only in that element, with no h1-h6 heading, keeps its identity.
    page = _page_html(PAGE_2).replace(f"<h1>{HEADING}</h1>", f'<div class="list-title">{HEADING}</div>')
    assert validate_page_shape(entry, {"source_page": f"{BASE}?page=2", "html": page}) == ""


def test_a_replayed_run_refuses_a_page_that_adds_no_new_book(monkeypatch: pytest.MonkeyPatch) -> None:
    page_data = _captured_run(monkeypatch)
    page_2, page_3 = page_data["list_pages"]
    copied = {**page_data, "list_pages": [page_2, {**page_3, "html": page_2["html"]}]}

    with pytest.raises(list_page_run.ListPageRunError, match="page 3 lists no book link an earlier page did not list"):
        captured_pages(copied, _source())


def test_a_hidden_anchor_is_not_a_book_of_the_list(monkeypatch: pytest.MonkeyPatch) -> None:
    hidden = (
        '<div hidden><a href="/book-reviews/author-7/book-7/">Book Number 7</a></div>'
        '<ul aria-hidden="true"><li><a href="/book-reviews/author-8/book-8/">Book Number 8</a></li></ul>'
        '<a style="display: none" href="/book-reviews/author-9/book-9/">Book Number 9</a>'
        '<span style="visibility:hidden !important"><a href="/book-reviews/x/y/">Hidden</a></span>'
    )
    run = ListPageRun.from_source(_source())
    assert run is not None
    page = _page_html([4]).replace("</ul>", "</ul>" + hidden)
    assert run.book_links(page, f"{BASE}?page=2") == (_book(4)[2],)

    # A page whose only links to new books are hidden lists none: it ends the run as an empty page.
    _Site(
        monkeypatch,
        {1: _page_html(PAGE_1), 2: _page_html(PAGE_2), 3: _page_html([]).replace("</ul>", "</ul>" + hidden)},
    )
    page_data, _debug = _fetch(_source())
    assert page_data["list_page_run_end"] == {"stop_page": 3, "stop_kind": "empty"}


def test_a_link_without_its_trailing_slash_is_the_same_book(monkeypatch: pytest.MonkeyPatch) -> None:
    unslashed = _page_html(PAGE_1).replace('/" class="card-text"', '" class="card-text"')
    _Site(monkeypatch, {1: _page_html(PAGE_1), 2: _page_html(PAGE_2), 3: unslashed, 4: _page_html(PAGE_1)})

    page_data, _debug = _fetch(_source())

    assert page_data["list_page_run_end"] == {"stop_page": 3, "stop_kind": "wrap"}
    assert list_page_run.run_book_link_count(page_data, _source()) == len(PAGE_1 + PAGE_2)


def test_codex_retries_a_page_answer_that_stores_copied_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_on_codex_cli: Any
) -> None:
    item, capture_path = _codex_item(tmp_path, monkeypatch)

    def fake_codex(command: Any, isolated: Path, response_path: Path, bounded_timeout: float) -> tuple[int, str]:
        batch = json.loads((isolated / "capture.json").read_text(encoding="utf-8"))
        entries = [_entry(number) for number in _page_numbers(batch)]
        if batch["source_page"].endswith("page=2"):
            entries[0] = {**entries[0], "article_body": REVIEW_PROSE}
        response_path.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        return (0, "")

    artifact = tmp_path / "artifact.json"
    agent = CodexCliExtractionAgent(timeout_seconds=600.0)
    with mock.patch.object(CodexCliExtractionAgent, "_run_codex", side_effect=fake_codex):
        attempt = agent.extract_with_timeout(item, capture_path, artifact, timeout_seconds=600.0)

    assert attempt.status is ExtractionStatus.INVALID_OUTPUT
    assert attempt.retryable is True
    assert attempt.diagnostic == "forbidden_copied_text"
    assert not artifact.exists()


def test_coverage_reads_the_rows_the_artifact_gate_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pin_on_codex_cli: Any
) -> None:
    item, capture_path = _codex_item(tmp_path, monkeypatch)

    def fake_codex(command: Any, isolated: Path, response_path: Path, bounded_timeout: float) -> tuple[int, str]:
        batch = json.loads((isolated / "capture.json").read_text(encoding="utf-8"))
        answer: dict[str, Any] = {"entries": [_entry(number) for number in _page_numbers(batch)]}
        if batch["source_page"] == BASE:
            # A stale alias beside the rows the gate reads first.
            answer["mentions"] = [_entry(1)]
        response_path.write_text(json.dumps(answer), encoding="utf-8")
        return (0, "")

    artifact = tmp_path / "artifact.json"
    agent = CodexCliExtractionAgent(timeout_seconds=600.0)
    with mock.patch.object(CodexCliExtractionAgent, "_run_codex", side_effect=fake_codex):
        attempt = agent.extract_with_timeout(item, capture_path, artifact, timeout_seconds=600.0)

    assert attempt.status is ExtractionStatus.PRODUCED, attempt.diagnostic
    answer = json.loads(artifact.read_text(encoding="utf-8"))
    assert "mentions" not in answer
    assert [entry["evidence_url"] for entry in answer["entries"]] == [
        _book(number)[2] for number in PAGE_1 + PAGE_2 + PAGE_3
    ]


def test_the_reprobe_next_action_carries_the_probe_flags(
    door_seam: DoorSeam, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from autoscout.source_feasibility import evaluate_source_feasibility
    from autoscout.source_onboarding_flow import failure_report
    from autoscout.source_onboarding_policy import SourceOnboardingError
    from autoscout.source_onboarding_policy import build_metadata

    site = _Site(monkeypatch, _wrapped_site())
    door_seam.opener(site)
    run_source_candidate_probe(
        [BASE],
        ["Paged Best Nonfiction"],
        ["media/curated list"],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    (capture_file,) = (tmp_path / "captures").iterdir()
    single_page = json.loads(capture_file.read_text(encoding="utf-8"))
    verdict = evaluate_source_feasibility({**_onboarding_options(), "url": BASE}, single_page)

    with pytest.raises(SourceOnboardingError) as raised:
        build_metadata(_onboarding_options(), single_page, verdict)
    report, _code = failure_report(
        [], raised.value.stage, raised.value.reason_code, raised.value.message, raised.value.details
    )

    assert report["next_action_code"] == "reprobe_list_page_run"
    assert report["reprobe_arguments"] == [
        "./scripts/add-source",
        "probe",
        "--url",
        BASE,
        "--re-probe",
        "--keep-captures",
        "<capture-directory>",
        "--list-page-query-param",
        "page",
        "--list-page-max-pages",
        "6",
        "--list-page-request-delay-seconds",
        str(DELAY),
        "--list-page-book-link-pattern",
        "^/book-reviews/",
    ]

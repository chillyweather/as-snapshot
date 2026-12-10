"""Issue #1316: the guards a Kirkus-shaped page run needs before it collects live.

1. A run that declares the list's book count fails by name when it links fewer
   books, live and replayed; the replay fixture minimises page 1 and still passes.
2. A declared book-link pattern decides which evidence URLs ground, so a genre link never does.
3. In a scoped card with a marked byline, only the byline's primary part names primary authors.
4. Requests of the Kirkus pass and of a best-of page run to one host are spaced by the larger delay,
   and a page run holds the host for all its pages. Its handoff is bounded and is not taken out of
   the run's own allowance.
5. A paced page run follows no redirect; the probe of a run takes its host before its HEAD.
6. The scaffold writes a declared entry scope for every exact list (Issue #1314).

The pages are the synthetic Kirkus-shaped pages of Issue #1311; the openers and the clock are fakes.
"""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.error
from contextlib import ExitStack
from datetime import date
from email.message import Message
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from itertools import pairwise
from pathlib import Path
from typing import Any
from typing import ClassVar

import pytest

import autoscout.list_page_run as list_page_run
from autoscout import host_pacing
from autoscout import kirkus_listing
from autoscout import web_door
from autoscout.capture_deadline import CAPTURE_DEADLINE_KEY
from autoscout.capture_deadline import CaptureDeadline
from autoscout.config import load_validated_config
from autoscout.list_page_run import ListPageRun
from autoscout.list_page_run import captured_pages
from autoscout.list_page_run import collect_list_page_run
from autoscout.list_page_run import validate_list_page_run_declaration
from autoscout.replay_fixtures import _serialize
from autoscout.replay_fixtures import build_replay_fixture_pair
from autoscout.source_collection import SourceCollection
from autoscout.source_collectors import CollectorRunError
from autoscout.source_collectors import fetch_agent_source_page
from autoscout.source_collectors.base import _validate_exact_book_list_mention
from autoscout.source_metadata import RANKING_FIELD_SPECS_BY_NAME
from autoscout.source_probe import run_source_candidate_probe
from tests.door_fakes import DoorSeam
from tests.test_issue_1311_entry_scope_rows import BASE
from tests.test_issue_1311_entry_scope_rows import HEADING
from tests.test_issue_1311_entry_scope_rows import HOST
from tests.test_issue_1311_entry_scope_rows import PATTERN
from tests.test_issue_1311_entry_scope_rows import SCOPE
from tests.test_issue_1311_entry_scope_rows import _book
from tests.test_issue_1311_entry_scope_rows import _grid
from tests.test_issue_1311_entry_scope_rows import _grid_with_author_span_of_book_2
from tests.test_issue_1311_entry_scope_rows import _Response
from tests.test_issue_1311_entry_scope_rows import _slug
from tests.test_kirkus_listing import REFERENCE as KIRKUS_REFERENCE
from tests.test_kirkus_listing import SOURCE as KIRKUS_SOURCE
from tests.test_kirkus_listing import site as kirkus_site

ROOT = Path(__file__).resolve().parents[1]
KIRKUS_BEST = "Kirkus Best Nonfiction 2026"
PILOT_CONFIG = ROOT / "configs" / "current-weekly-pilot.json"
DELAY = 10


def _run_declaration(**overrides: Any) -> dict[str, Any]:
    return {
        "list_page_query_param": "page",
        "list_page_max_pages": 6,
        "list_page_request_delay_seconds": DELAY,
        "list_page_book_link_pattern": PATTERN,
        **overrides,
    }


def _source(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "Rows Best Nonfiction",
        "family": "media/curated list",
        "signal_family": "media/curated list",
        "url": BASE,
        "language": "en",
        "metadata_exact_book_list": True,
        "expected_page_heading": HEADING,
        "entry_scope_selector": SCOPE,
        **_run_declaration(),
        **overrides,
    }


# The Kirkus list shape: nine cards a page, three to a row, each with a genre link beside its title.
PAGE_1 = list(range(1, 10))
PAGE_2 = list(range(10, 19))
SHORT_SITE = {BASE: PAGE_1, f"{BASE}?page=2": PAGE_2, f"{BASE}?page=3": []}


class _Site:
    """A fake opener serving Kirkus-shaped pages, recording every request and pause.

    It is the Web Door's transport, which a page run's pages go through (#1389), and the package's ``urlopen``.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, pages: dict[str, list[int]]) -> None:
        self.pages = pages
        self.urls: list[str] = []
        self.pauses: list[float] = []
        monkeypatch.setattr(web_door, "transport", self)
        monkeypatch.setattr(list_page_run, "default_pause", self.pauses.append)

    def __call__(self, request: Any, timeout: float = 0.0, handlers: Any = ()) -> _Response:
        self.urls.append(request.full_url)
        return _Response(request.full_url, _grid(self.pages[request.full_url], genre=True))


# 1. The declared book count ------------------------------------------------


@pytest.mark.parametrize("value", [0, -3, "100", True, 2.5])
def test_validation_refuses_an_expected_book_count_that_is_not_a_positive_integer(value: Any) -> None:
    error = validate_list_page_run_declaration(_source(list_page_expected_books=value))

    assert error == "list_page_expected_books must be a positive integer"


def test_validation_accepts_a_positive_expected_book_count_and_refuses_it_without_the_run() -> None:
    assert validate_list_page_run_declaration(_source(list_page_expected_books=100)) == ""
    alone = {
        key: value for key, value in _source(list_page_expected_books=100).items() if key not in _run_declaration()
    }

    assert validate_list_page_run_declaration(alone).startswith("list page run is missing: ")


def test_the_expected_book_count_is_a_probe_and_add_source_flag() -> None:
    assert RANKING_FIELD_SPECS_BY_NAME["list_page_expected_books"].probe_option == "--list-page-expected-books"


def test_an_empty_page_3_among_kirkus_shaped_pages_fails_the_live_run_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    site = _Site(monkeypatch, SHORT_SITE)

    with pytest.raises(CollectorRunError) as raised:
        fetch_agent_source_page(Path("."), Path("."), _source(list_page_expected_books=27), reference_date=date.today())

    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_run_short"
    assert "linked 18 books, fewer than the declared list_page_expected_books=27" in str(raised.value)
    assert site.urls == [BASE, f"{BASE}?page=2", f"{BASE}?page=3"]


def test_the_same_pages_are_kept_when_they_link_the_declared_count(monkeypatch: pytest.MonkeyPatch) -> None:
    _Site(monkeypatch, SHORT_SITE)

    page_data, debug = fetch_agent_source_page(
        Path("."), Path("."), _source(list_page_expected_books=18), reference_date=date.today()
    )

    assert debug["list_page_count"] == 2
    assert page_data["list_page_run_end"] == {"stop_page": 3, "stop_kind": "empty"}


def test_the_probe_refuses_a_run_short_of_its_declared_count(
    door_seam: DoorSeam, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(list_page_run, "default_pause", lambda _seconds: None)

    def opener(request: Any, timeout: float = 0.0) -> _Response:
        return _Response(request.full_url, _grid(SHORT_SITE[request.full_url], genre=True))

    door_seam.opener(opener)
    report, _exit_code = run_source_candidate_probe(
        [BASE],
        ["Rows Best Nonfiction"],
        ["media/curated list"],
        entry_scope_selectors=[SCOPE],
        contract_metadata=[_run_declaration(list_page_expected_books=27)],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )

    (result,) = report["candidates"]
    assert (result["outcome"], result["reason_code"]) == ("reject", "list_page_run_short")


def _kirkus_source() -> dict[str, Any]:
    return next(source for source in load_validated_config(PILOT_CONFIG)["sources"] if source["name"] == KIRKUS_BEST)


def _replay_kirkus_fixture(tmp_path: Path, page: dict[str, Any]) -> dict[str, Any]:
    """Replay the onboarded Kirkus source from *page*, a copy of its committed fixture."""
    source = _kirkus_source()
    page_bytes = _serialize(page)
    (tmp_path / "page.json").write_bytes(page_bytes)
    extraction = json.loads((ROOT / "configs" / source["extraction_response_file"]).read_text(encoding="utf-8"))
    extraction["capture_sha256"] = hashlib.sha256(page_bytes).hexdigest()
    (tmp_path / "extraction.json").write_bytes(_serialize(extraction))
    replayed = {
        **source,
        "source_page_fixture_file": str(tmp_path / "page.json"),
        "extraction_response_file": str(tmp_path / "extraction.json"),
    }
    result = SourceCollection(PILOT_CONFIG, tmp_path / "out", "2026-12-04").collect([replayed])
    (run,) = result.source_runs
    return run


def _kirkus_fixture() -> dict[str, Any]:
    source = _kirkus_source()
    page: dict[str, Any] = json.loads((ROOT / "configs" / source["source_page_fixture_file"]).read_text("utf-8"))
    return page


def test_a_replayed_kirkus_capture_whose_page_3_ended_the_list_fails_by_name(tmp_path: Path) -> None:
    page = _kirkus_fixture()
    page["list_pages"] = page["list_pages"][:1]
    page["list_page_run_end"] = {**page["list_page_run_end"], "stop_page": 3, "stop_kind": "empty"}

    run = _replay_kirkus_fixture(tmp_path, page)

    assert (run["source_name"], run["status"]) == (KIRKUS_BEST, "failed")
    assert run["debug_metadata"]["safe_failure_status"] == "list_page_run_short"
    # Page 1 listed 9 books before the fixture kept its 3 samples; page 2 lists 9.
    assert "linked 18 books, fewer than the declared list_page_expected_books=100" in run["reason"]


def test_the_minimised_kirkus_fixture_still_replays_as_the_100_book_run(tmp_path: Path) -> None:
    run = _replay_kirkus_fixture(tmp_path, _kirkus_fixture())

    assert (run["source_name"], run["status"]) == (KIRKUS_BEST, "collected")


def _first_page_links(numbers: range | list[int]) -> list[str]:
    """Page 1's book links as a replay fixture records them: as the page linked them, trailing slash included."""
    return [_book(number)[2] for number in numbers]


def _invalid_recorded_links() -> list[Any]:
    links = _first_page_links(PAGE_1)
    return [
        9,
        [],
        links[1:],  # misses a book page 1 still links
        [*links, links[0]],  # lists a book twice
        [*links, links[0].rstrip("/")],  # lists a book twice, once without its trailing slash
        [*links, f"{HOST}/discover-books/nonfiction"],  # names a link that is no book of the list
        [f"{link}#reviews" for link in links],  # not recorded as a book link: it keeps a fragment
        [link.removeprefix(HOST) for link in links],  # not recorded as a book link: it is relative
    ]


@pytest.mark.parametrize("recorded", _invalid_recorded_links())
def test_a_fixture_whose_recorded_first_page_links_do_not_hold_its_page_1_is_refused(recorded: Any) -> None:
    page = {
        "source_page": BASE,
        "html": _grid(PAGE_1, genre=True),
        "list_pages": [{"page_number": 2, "source_page": f"{BASE}?page=2", "html": _grid(PAGE_2, genre=True)}],
        "list_page_run_end": {"stop_page": 3, "stop_kind": "wrap", "minimised_first_page_book_links": recorded},
    }

    with pytest.raises(list_page_run.ListPageRunError) as raised:
        captured_pages(page, _source())

    assert raised.value.reason_code == "list_page_capture"


def test_a_book_of_the_minimised_page_1_listed_again_on_page_2_is_counted_once() -> None:
    # Page 1 listed books 1 to 9 and the fixture keeps 1 to 3; page 2 lists 9 again, and 10.
    page = {
        "source_page": BASE,
        "html": _grid([1, 2, 3], genre=True),
        "list_pages": [{"page_number": 2, "source_page": f"{BASE}?page=2", "html": _grid([9, 10], genre=True)}],
        "list_page_run_end": {
            "stop_page": 3,
            "stop_kind": "wrap",
            "minimised_first_page_book_links": _first_page_links(PAGE_1),
        },
    }

    # The full capture counts 10 distinct books, so does the fixture.
    assert len(captured_pages(page, _source(list_page_expected_books=10))) == 2
    with pytest.raises(list_page_run.ListPageRunError) as raised:
        captured_pages(page, _source(list_page_expected_books=11))
    assert raised.value.reason_code == "list_page_run_short"
    assert "linked 10 books" in str(raised.value)


def _rows_probe_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expected_books: int, pattern: str = PATTERN
) -> dict[str, Any]:
    monkeypatch.setattr(list_page_run, "default_pause", lambda _seconds: None)
    pages = {BASE: PAGE_1, f"{BASE}?page=2": PAGE_2, f"{BASE}?page=3": PAGE_1}

    def opener(request: Any, timeout: float = 0.0) -> _Response:
        return _Response(request.full_url, _grid(pages[request.full_url], genre=True))

    DoorSeam(monkeypatch).opener(opener)
    report, _exit_code = run_source_candidate_probe(
        [BASE],
        ["Rows Best Nonfiction"],
        ["media/curated list"],
        entry_scope_selectors=[SCOPE],
        contract_metadata=[
            _run_declaration(list_page_expected_books=expected_books, list_page_book_link_pattern=pattern)
        ],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    (result,) = report["candidates"]
    assert (result["outcome"], result["reason_code"]) == ("accept", "ok")
    (capture_file,) = (tmp_path / "captures").iterdir()
    evidence: dict[str, Any] = json.loads(capture_file.read_text(encoding="utf-8"))
    return evidence


def _rows_fixture_pair(evidence: dict[str, Any]) -> Any:
    return build_replay_fixture_pair(
        BASE,
        "rows-best-nonfiction",
        evidence,
        signal_strength="major media list",
        candidate_category="adult nonfiction",
        contract_metadata=evidence["contract_metadata"],
        helper_metadata={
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
                for number in range(1, 4)
            ],
        },
    )


def test_a_replay_fixture_of_a_counted_run_records_page_1_before_it_minimises_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = _rows_probe_evidence(tmp_path, monkeypatch, expected_books=18)
    assert evidence["contract_metadata"]["list_page_expected_books"] == 18

    pair = _rows_fixture_pair(evidence)

    assert pair.page["list_page_run_end"] == {
        "stop_page": 3,
        "stop_kind": "wrap",
        "minimised_first_page_book_links": _first_page_links(PAGE_1),
    }
    source = _source(list_page_expected_books=18)
    # Page 1 keeps its 3 samples, so the fixture links 12 books; it stands for the 18 the run read.
    assert list_page_run.run_book_link_count(pair.page, source) == 3 + 9
    assert len(captured_pages(pair.page, source)) == 2
    with pytest.raises(list_page_run.ListPageRunError) as raised:
        captured_pages(pair.page, _source(list_page_expected_books=19))
    assert raised.value.reason_code == "list_page_run_short"


def test_a_pattern_that_asks_for_the_trailing_slash_accepts_page_1s_recorded_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The site links /book-reviews/<author>/<title>/; the pattern asks for that slash (Issue #1316, review round 3).
    pattern = "^/book-reviews/[^/]+/[^/]+/$"
    evidence = _rows_probe_evidence(tmp_path, monkeypatch, expected_books=18, pattern=pattern)

    pair = _rows_fixture_pair(evidence)

    recorded = pair.page["list_page_run_end"]["minimised_first_page_book_links"]
    assert recorded == _first_page_links(PAGE_1)
    source = _source(list_page_expected_books=18, list_page_book_link_pattern=pattern)
    assert len(captured_pages(pair.page, source)) == 2


# 2. Genre links never ground -------------------------------------------------


GENRE_URL = f"{HOST}/discover-books/nonfiction"


def _mention(title: str, authors: list[str], evidence_url: str) -> dict[str, Any]:
    return {
        "title": title,
        "primary_authors": authors,
        "source_url": BASE,
        "evidence_url": evidence_url,
        "signal_type": "media/curated list",
        "english_title": title,
        "search_translation": "Книга",
        "author_transliteration_note": "Автор",
    }


def _violation(source: dict[str, Any], html: str, mention: dict[str, Any]) -> str:
    return _validate_exact_book_list_mention(mention, mention, source, {"source_page": BASE, "html": html})


def _genre_grid_with_a_plain_byline_on_book_2() -> str:
    """Kirkus-shaped cards with genre links; book 2's author is plain text, so it grounds read flat too."""
    _title, author, _link = _book(2)
    html = _grid(PAGE_1, genre=True)
    original = f'<span class="by-author">by <a href="/author/mara-barlow/">{author}</a></span>'
    assert original in html
    return html.replace(original, f'<span class="by-author">by {author}</span>')


@pytest.mark.parametrize("scope", [SCOPE, ""])
def test_a_genre_row_is_refused_when_the_source_declares_its_book_link_pattern(scope: str) -> None:
    html = _genre_grid_with_a_plain_byline_on_book_2()
    genre_row = _mention("NONFICTION", [_book(1)[1]], GENRE_URL)
    undeclared = {
        key: value for key, value in _source(entry_scope_selector=scope).items() if key not in _run_declaration()
    }
    # Without the declaration the genre link sits beside an author, and grounds as before.
    assert _violation(undeclared, html, genre_row) == ""

    declared = _source(entry_scope_selector=scope)
    assert "not grounded" in _violation(declared, html, genre_row)
    assert _violation(declared, html, _mention(_book(2)[0], [_book(2)[1]], _book(2)[2])) == ""


def test_a_replayed_run_drops_a_genre_row_and_keeps_its_books(monkeypatch: pytest.MonkeyPatch) -> None:
    from autoscout.source_collectors.agent_mentions import agent_extraction_mentions_from_response

    _Site(monkeypatch, {**SHORT_SITE, f"{BASE}?page=3": PAGE_1})
    source = _source()
    page_data, _debug = fetch_agent_source_page(Path("."), Path("."), source, reference_date=date.today())
    book_rows = [
        {
            **_mention(*_book(number)[:1], [_book(number)[1]], _book(number)[2]),
            "signal_strength": "minor mention",
            "evidence_note": "Listed.",
        }
        for number in (1, 10)
    ]
    genre_row = {**book_rows[0], "title": "NONFICTION", "evidence_url": GENRE_URL}

    mentions, dropped = agent_extraction_mentions_from_response(
        page_data, {"mentions": [*book_rows, genre_row]}, source, "2026-12-04"
    )

    assert [mention["evidence_url"] for mention in mentions] == [_book(1)[2], _book(10)[2]]
    assert [row["title"] for row in dropped] == ["NONFICTION"]


# 3. Secondary contributors never ground as primary authors -------------------


@pytest.mark.parametrize(
    ("byline", "primary", "secondary"),
    [
        ("by Rosa Montero ; translated by Lindsey Ford", "Rosa Montero", "Lindsey Ford"),
        ("by Kai Bird with Susan Goldmark", "Kai Bird", "Susan Goldmark"),
        # A co-writer with a quoted nickname, as Kirkus prints one (Issue #1316).
        ("by Grandmaster Flash with Robert “Scoop” Jackson", "Grandmaster Flash", "Robert “Scoop” Jackson"),
        (
            'by <a href="/author/rosa-montero/">Rosa Montero</a> ; translated by '
            '<a href="/author/lindsey-ford/">Lindsey Ford</a>',
            "Rosa Montero",
            "Lindsey Ford",
        ),
        # The translator's own link reads "by Lindsey Ford" and is marked an author link:
        # the enclosing byline's cut still decides (Issue #1316, review round 2).
        (
            'by <a href="/author/rosa-montero/">Rosa Montero</a> ; translated '
            '<a itemprop="author" href="/author/lindsey-ford/">by Lindsey Ford</a>',
            "Rosa Montero",
            "Lindsey Ford",
        ),
        (
            'by Rosa Montero ; translated <a href="/author/lindsey-ford/">by Lindsey Ford</a>',
            "Rosa Montero",
            "Lindsey Ford",
        ),
        # A single-name co-writer after "with" (Issue #1316, review round 2).
        ("by Kai Bird with Cher", "Kai Bird", "Cher"),
    ],
)
def test_a_secondary_contributor_of_a_marked_byline_never_grounds_as_a_primary_author(
    byline: str, primary: str, secondary: str
) -> None:
    html = _grid_with_author_span_of_book_2(byline)
    source = _source()
    title, _author, link = _book(2)

    assert _violation(source, html, _mention(title, [primary], link)) == ""
    assert "not grounded" in _violation(source, html, _mention(title, [secondary], link))
    assert "not grounded" in _violation(source, html, _mention(title, [primary, secondary], link))


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_linked_contributor_after_the_cut_of_the_cards_byline_line_never_grounds(wrapped: bool) -> None:
    # Review round 3: the card's plain text "by Rosa Montero ; translated" is followed by an author-marked
    # link of its own reading "by Lindsey Ford"; the cut of the whole line decides, so she is no author.
    plain = "by Rosa Montero ; translated"
    byline = f'<span class="by-author">{plain}</span>' if wrapped else plain
    original = f'<span class="by-author">by <a href="/author/{_slug(2)}/">{_book(2)[1]}</a></span>'
    html = _grid([1, 2, 3])
    assert original in html
    html = html.replace(original, f'{byline} <a itemprop="author" href="/author/lindsey-ford/">by Lindsey Ford</a>')
    source = _source()
    title, _author, link = _book(2)

    assert _violation(source, html, _mention(title, ["Rosa Montero"], link)) == ""
    assert "not grounded" in _violation(source, html, _mention(title, ["Lindsey Ford"], link))
    assert "not grounded" in _violation(source, html, _mention(title, ["Rosa Montero", "Lindsey Ford"], link))


def test_the_probe_still_reads_no_author_in_a_with_phrase_while_grounding_cuts_before_it() -> None:
    from autoscout.author_spans import _marker_author
    from autoscout.author_spans import marked_byline_grounding_primary

    # The probe's own author is unchanged: "With Care" is no contributor, so it names no author.
    assert _marker_author("By: Made With Care") == ""
    assert marked_byline_grounding_primary("by Kai Bird with Cher") == "Kai Bird"
    assert marked_byline_grounding_primary("by Grandmaster Flash with Robert “Scoop” Jackson") == "Grandmaster Flash"
    # A lowercase word after "with" is no contributor, and a name that merely contains "with" is kept whole.
    assert marked_byline_grounding_primary("by Mara Abbott with love") == "Mara Abbott with love"
    assert marked_byline_grounding_primary("by Anna With-Sørensen") == "Anna With-Sørensen"
    assert marked_byline_grounding_primary("Kai Bird with Cher") is None


def test_a_card_without_a_marked_byline_keeps_todays_rule() -> None:
    html = _grid_with_author_span_of_book_2("Rosa Montero")
    title, _author, link = _book(2)

    assert _violation(_source(), html, _mention(title, ["Rosa Montero"], link)) == ""


# 4. One pause between two requests to one host -------------------------------


class _VirtualClock:
    """Seconds that pass only when a collector waits; thread-safe, so two collectors may share it."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.now = 1000.0

    def __call__(self) -> float:
        with self._lock:
            return self.now

    def wait(self, seconds: float) -> None:
        with self._lock:
            self.now += seconds


KIRKUS_HOST = "https://www.kirkusreviews.com"
BEST_OF = f"{KIRKUS_HOST}/best-of/2026/nonfiction/books/"
BEST_OF_PAGES = {BEST_OF: PAGE_1, f"{BEST_OF}?page=2": PAGE_2, f"{BEST_OF}?page=3": PAGE_1}
KIRKUS_DELAY = float(KIRKUS_SOURCE["kirkus_request_delay_seconds"])


def _best_of_run() -> ListPageRun:
    run = ListPageRun.from_source({**_source(), "url": BEST_OF})
    assert run is not None
    return run


class _Requests:
    """The requests both collectors sent, each with the virtual second it was sent at."""

    def __init__(self, clock: _VirtualClock) -> None:
        self.clock = clock
        self.sent: list[tuple[float, str, str]] = []
        self._lock = threading.Lock()

    def record(self, collector: str, url: str) -> None:
        with self._lock:
            self.sent.append((self.clock(), collector, url))

    def best_of_page(self, _number: int, url: str) -> tuple[str, str]:
        self.record("best-of", url)
        return _grid(BEST_OF_PAGES[url], genre=True), url


def _kirkus_pass(requests: _Requests, clock: _VirtualClock) -> None:
    fetch, _seen, _pauses = kirkus_site()

    def recorded(url: str) -> Any:
        requests.record("kirkus", url)
        return fetch(url)

    kirkus_listing.collect(KIRKUS_SOURCE, KIRKUS_REFERENCE, recorded, clock.wait)


def test_one_host_waits_the_larger_delay_after_another_collectors_request(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _VirtualClock()
    monkeypatch.setattr(host_pacing, "clock", clock)
    kirkus, best_of, waits = object(), object(), []

    def wait(seconds: float) -> None:
        waits.append(seconds)
        clock.wait(seconds)

    with web_door.admit(f"{KIRKUS_HOST}/a", 20, owner=kirkus, wait=wait):
        clock.wait(1)  # The request takes a second.
    clock.wait(5)
    with web_door.admit(f"{KIRKUS_HOST}/b", 10, owner=best_of, wait=wait):
        pass
    # The run's own next request is spaced by its own pause, which it waits before the gate.
    clock.wait(10)
    with web_door.admit(f"{KIRKUS_HOST}/c", 10, owner=best_of, wait=wait):
        pass
    with web_door.admit(f"{KIRKUS_HOST}/d", 20, owner=kirkus, wait=wait):
        pass
    with web_door.admit("https://other.example.test/e", 20, owner=kirkus, wait=wait):
        pass

    # b: 20 seconds after a finished, 6 of which had passed; d: max(20, 10) after c; another host: none.
    assert waits == [15.0, 20.0]


def test_a_best_of_page_run_after_the_kirkus_pass_waits_the_kirkus_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _VirtualClock()
    monkeypatch.setattr(host_pacing, "clock", clock)
    requests = _Requests(clock)

    _kirkus_pass(requests, clock)
    collect_list_page_run(_best_of_run(), requests.best_of_page, wait=clock.wait)

    last_kirkus = max(sent for sent, collector, _url in requests.sent if collector == "kirkus")
    first_best_of = min(sent for sent, collector, _url in requests.sent if collector == "best-of")
    assert first_best_of - last_kirkus == KIRKUS_DELAY > DELAY


def _kirkus_best_of_page(number: int) -> str:
    """Page *number* of a 12-page Kirkus best-of list, nine books each; page 13 wraps to page 1."""
    if number > 12:
        number = 1
    return _grid(PAGE_1, genre=True).replace('href="/book-reviews/', f'href="/book-reviews/page-{number}-')


def test_a_best_of_page_run_holds_the_host_against_the_kirkus_pass_and_keeps_its_allowance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autoscout.runtime_budget import CAPTURE_SOURCE_TIMEOUT_SECONDS
    from autoscout.runtime_budget import capture_source_allowance_for

    clock = _VirtualClock()
    monkeypatch.setattr(host_pacing, "clock", clock)
    requests = _Requests(clock)
    source = _kirkus_source()
    run = ListPageRun.from_source(source)
    assert run is not None and run.url == BEST_OF and run.delay_seconds == DELAY
    kirkus_paused, run_started, kirkus_polled = threading.Event(), threading.Event(), threading.Event()
    polls: list[float] = []
    failures: list[BaseException] = []
    span: list[float] = []

    def kirkus_pause(seconds: float) -> None:
        if seconds == host_pacing.HOST_POLL_SECONDS:
            # A wait for the held host overlaps the run's own time, so it adds none on the virtual clock.
            polls.append(seconds)
            kirkus_polled.set()
            threading.Event().wait(0.001)
            return
        clock.wait(seconds)
        if not kirkus_paused.is_set():
            # The pass's own pause after its first request ends once the page run has the host.
            kirkus_paused.set()
            assert run_started.wait(timeout=10)

    def kirkus_pass() -> None:
        fetch, _seen, _pauses = kirkus_site()

        def recorded(url: str) -> Any:
            requests.record("kirkus", url)
            return fetch(url)

        try:
            kirkus_listing.collect(KIRKUS_SOURCE, KIRKUS_REFERENCE, recorded, kirkus_pause)
        except BaseException as exc:  # pragma: no cover - reported below
            failures.append(exc)

    def best_of_page(number: int, url: str) -> tuple[str, str]:
        requests.record("best-of", url)
        run_started.set()
        if number == 1:
            # The run holds the host until the Kirkus pass has polled for it, so the poll never races the run's end.
            assert kirkus_polled.wait(timeout=10)
        return _kirkus_best_of_page(number), url

    def best_of_run() -> None:
        started = clock()
        try:
            pages, end = collect_list_page_run(run, best_of_page, wait=clock.wait)
            assert (len(pages), end.stop_page) == (12, 13)
        except BaseException as exc:  # pragma: no cover - reported below
            failures.append(exc)
        span.append(clock() - started)

    kirkus = threading.Thread(target=kirkus_pass)
    kirkus.start()
    # The best-of run starts while the Kirkus pass waits its own pause after its first request.
    assert kirkus_paused.wait(timeout=10)
    best_of = threading.Thread(target=best_of_run)
    best_of.start()
    best_of.join(timeout=30)
    kirkus.join(timeout=30)

    assert not kirkus.is_alive() and not best_of.is_alive() and failures == []
    ordered = sorted(requests.sent)
    order = [collector for _sent, collector, _url in ordered]
    first, last = order.index("best-of"), len(order) - 1 - order[::-1].index("best-of")
    # The run's 13 requests, 12 pages and the page that wraps, are never interleaved.
    assert order[first : last + 1] == ["best-of"] * 13
    assert order[:first] == ["kirkus"] and "kirkus" in order[last + 1 :]
    # The Kirkus pass waited for the host while the run held it.
    assert polls
    # The run kept only its own pause between its pages, so it stays inside its capture allowance.
    run_times = [sent for sent, collector, _url in ordered if collector == "best-of"]
    assert [later - earlier for earlier, later in pairwise(run_times)] == [DELAY] * 12
    (run_span,) = span
    assert run_span <= capture_source_allowance_for(source, CAPTURE_SOURCE_TIMEOUT_SECONDS)
    # The Kirkus pass resumed the larger delay after the run's last request.
    assert ordered[last + 1][0] - ordered[last][0] == KIRKUS_DELAY
    for (earlier, one, _a), (later, other, _b) in pairwise(ordered):
        spacing = KIRKUS_DELAY if "kirkus" in {one, other} else DELAY
        assert later - earlier >= spacing, (one, other, later - earlier)


class _HandoffCapture:
    """A live capture of a 12-page best-of run while a Kirkus pass request to the host is in flight.

    Every request of the run takes its whole 10-second allowance on the virtual clock. The Kirkus
    request ends *in_flight_seconds* after the capture starts, or never, and declared a 20-second delay.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, in_flight_seconds: float | None, stage_seconds: float):
        from autoscout.runtime_budget import CAPTURE_SOURCE_TIMEOUT_SECONDS
        from autoscout.runtime_budget import capture_source_allowance_for

        self.clock = _VirtualClock()
        monkeypatch.setattr(host_pacing, "clock", self.clock)
        monkeypatch.setattr(web_door, "transport", self._open)
        monkeypatch.setattr(list_page_run, "default_pause", self._pause)
        self.sent: list[tuple[float, str]] = []
        self.started = self.clock()
        self.in_flight_seconds = in_flight_seconds
        self.source = _source(url=BEST_OF, list_page_max_pages=14)
        self.allowance = capture_source_allowance_for(self.source, CAPTURE_SOURCE_TIMEOUT_SECONDS)
        self.source[CAPTURE_DEADLINE_KEY] = CaptureDeadline.starting_at(
            self.started, self.allowance, self.clock, stage_expires_at=self.started + stage_seconds
        )
        self.kirkus = ExitStack()
        self.kirkus.enter_context(
            web_door.admit(f"{KIRKUS_HOST}/coming-soon", KIRKUS_DELAY, owner=object(), wait=self.clock.wait)
        )

    def _pause(self, seconds: float) -> None:
        self.clock.wait(seconds)
        if self.in_flight_seconds is not None and self.clock() >= self.started + self.in_flight_seconds:
            self.kirkus.close()  # The Kirkus response arrives; the gate records when its request finished.

    def _open(self, request: Any, timeout: float = 0.0, handlers: Any = ()) -> _Response:
        self.sent.append((self.clock(), request.full_url))
        self.clock.wait(10)
        number = int(request.full_url.rpartition("page=")[2]) if "page=" in request.full_url else 1
        return _Response(request.full_url, _kirkus_best_of_page(number))

    def capture(self) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            return fetch_agent_source_page(Path("."), Path("."), self.source, reference_date=date.today())
        finally:
            self.kirkus.close()


def test_a_page_run_after_a_25_second_handoff_keeps_its_whole_allowance(monkeypatch: pytest.MonkeyPatch) -> None:
    # Review round 3: the Kirkus request is in flight for 5 more seconds, then its 20-second delay runs.
    capture = _HandoffCapture(monkeypatch, in_flight_seconds=5, stage_seconds=900)
    assert capture.allowance == 270

    page_data, debug = capture.capture()

    assert debug["list_page_count"] == 12
    assert page_data["list_page_run_end"] == {"stop_page": 13, "stop_kind": "wrap"}
    first_request, last_request = capture.sent[0][0], capture.sent[-1][0]
    # The handoff took 25 seconds; then 13 requests of 10 seconds and 12 delays of 10 seconds.
    assert first_request - capture.started == 25
    assert len(capture.sent) == 13
    assert last_request + 10 - first_request == 250
    # The whole capture outlasted the 270-second allowance, which the handoff was not taken out of.
    assert last_request + 10 - capture.started > capture.allowance


def test_a_page_run_whose_host_stays_busy_past_its_handoff_fails_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    capture = _HandoffCapture(monkeypatch, in_flight_seconds=None, stage_seconds=900)

    with pytest.raises(CollectorRunError) as raised:
        capture.capture()

    assert raised.value.status == "failed"
    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_host_busy"
    assert capture.sent == []
    # It waited one request allowance and the larger declared delay, the Kirkus pass's 20 seconds, no longer.
    assert capture.clock() - capture.started == 10 + KIRKUS_DELAY


def test_a_page_run_whose_handoff_would_pass_the_capture_deadline_fails_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Kirkus response arrives at once, and its 20-second delay would end after the stage's deadline.
    capture = _HandoffCapture(monkeypatch, in_flight_seconds=0, stage_seconds=15)

    with pytest.raises(CollectorRunError) as raised:
        capture.capture()

    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_host_busy"
    assert "before the capture deadline" in str(raised.value)
    assert capture.sent == []


def _waiting_kirkus_pass(tmp_path: Path, **kwargs: Any) -> tuple[dict[str, Any], list[str]]:
    """Run the weekly Kirkus stage while a best-of page run holds the host and never lets it go."""
    from autoscout.kirkus_precollection import weekly_stage
    from tests.test_kirkus_listing import _pass_config

    fetch, seen, _pauses = kirkus_site()
    with web_door.lease(BEST_OF, DELAY, owner=object(), wait=lambda _seconds: None):
        report = weekly_stage(_pass_config(tmp_path), tmp_path / "run", KIRKUS_REFERENCE, fetch=fetch, **kwargs)
    return report, seen


def test_a_kirkus_pass_waiting_for_a_held_host_ends_at_its_budget(tmp_path: Path) -> None:
    now = [0.0]

    def pause(seconds: float) -> None:
        now[0] += seconds

    report, seen = _waiting_kirkus_pass(tmp_path, pause=pause, monotonic=lambda: now[0], budget_seconds=45.0)

    assert (report["status"], report["reason_code"]) == ("not_collected", "kirkus_time_budget")
    # It sent no request, and waited no longer than its budget.
    assert seen == [] and now[0] <= 45.0


def test_a_kirkus_pass_waiting_for_a_held_host_ends_on_the_stop_request(tmp_path: Path) -> None:
    stop = threading.Event()
    stop.set()

    report, seen = _waiting_kirkus_pass(tmp_path, stop_requested=stop)

    assert (report["status"], report["reason_code"]) == ("not_collected", "kirkus_time_budget")
    assert seen == []


# 5. A redirect inside a paced page run is a wrong target, never a second request ----


class _RedirectingHandler(BaseHTTPRequestHandler):
    """Page 1 of a Kirkus-shaped list; every numbered page answers a redirect to another URL."""

    paths: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        self.paths.append(self.path)
        if "page=" in self.path:
            self.send_response(302)
            self.send_header("Location", "/best-of/2026/nonfiction/books/?page=99")
            self.end_headers()
            return
        body = _grid(PAGE_1, genre=True).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: Any) -> None:
        pass


def test_a_redirected_numbered_page_fails_the_run_as_a_wrong_target_without_following_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Web Door's own transport, as a live run uses; the site is on this machine.
    monkeypatch.setattr(list_page_run, "default_pause", lambda _seconds: None)
    _RedirectingHandler.paths = []
    server = HTTPServer(("127.0.0.1", 0), _RedirectingHandler)
    # A short poll interval, so shutdown() does not wait out the default half second (#1341).
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/best-of/2026/nonfiction/books/"
        with pytest.raises(CollectorRunError) as raised:
            fetch_agent_source_page(Path("."), Path("."), _source(url=url), reference_date=date.today())
    finally:
        server.shutdown()
        server.server_close()

    assert raised.value.debug_metadata["safe_failure_status"] == "list_page_wrong_target"
    assert "List page 2 answered a redirect (HTTP 302)" in str(raised.value)
    # Page 2 was requested once; its redirect was never followed.
    assert _RedirectingHandler.paths == ["/best-of/2026/nonfiction/books/", "/best-of/2026/nonfiction/books/?page=2"]


def _probe_rows_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Any) -> tuple[dict[str, Any], list[Any]]:
    """Probe the rows source's declared run; *answer* serves each request the Web Door's transport sends.

    Returns the probe's result and every request sent, as (transport, method, URL). Every request of the
    probe goes through the door (#1393); a redirect the run followed would be a second request here.
    """
    sent: list[Any] = []

    def no_redirect(request: Any, timeout: float, handlers: Any = ()) -> Any:
        sent.append(("no-redirect", request.get_method(), request.full_url))
        return answer(request)

    monkeypatch.setattr(web_door, "transport", no_redirect)
    report, _exit_code = run_source_candidate_probe(
        [BASE],
        ["Rows Best Nonfiction"],
        ["media/curated list"],
        entry_scope_selectors=[SCOPE],
        contract_metadata=[_run_declaration()],
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    (result,) = report["candidates"]
    return result, sent


# Where every moved page points: on the run's own host, so only the redirect rule keeps it from being requested.
MOVED_TO = f"{HOST}/moved-elsewhere/"


def _moved(request: Any) -> Any:
    headers = Message()
    headers["Location"] = MOVED_TO
    raise urllib.error.HTTPError(request.full_url, 301, "Moved Permanently", headers, None)  # type: ignore[arg-type]


def test_the_probe_page_run_follows_no_redirect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(list_page_run, "default_pause", lambda _seconds: None)

    def numbered_pages_move(request: Any) -> Any:
        if "page=" in request.full_url:
            return _moved(request)
        return _Response(request.full_url, _grid(PAGE_1, genre=True))

    result, sent = _probe_rows_run(tmp_path, monkeypatch, numbered_pages_move)

    assert (result["outcome"], result["reason_code"]) == ("reject", "list_page_wrong_target")
    assert "List page 2 answered a redirect (HTTP 301)" in result["reason"]
    # Page 1 included, every request of the run goes by the transport that follows none (review round 3).
    assert sent == [
        ("no-redirect", "HEAD", BASE),
        ("no-redirect", "GET", BASE),
        ("no-redirect", "GET", f"{BASE}?page=2"),
    ]
    assert MOVED_TO not in [url for _transport, _method, url in sent]


def test_a_redirect_on_page_1_of_a_probed_run_is_a_wrong_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(list_page_run, "default_pause", lambda _seconds: None)

    result, sent = _probe_rows_run(tmp_path, monkeypatch, _moved)

    assert (result["outcome"], result["reason_code"]) == ("reject", "list_page_wrong_target")
    assert "List page 1 answered a redirect (HTTP 301)" in result["reason"]
    assert sent == [("no-redirect", "HEAD", BASE)]
    assert MOVED_TO not in [url for _transport, _method, url in sent]


def test_the_probe_of_a_run_takes_its_host_before_its_head(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _VirtualClock()
    monkeypatch.setattr(host_pacing, "clock", clock)
    monkeypatch.setattr(list_page_run, "default_pause", clock.wait)
    pages = {BASE: PAGE_1, f"{BASE}?page=2": PAGE_2, f"{BASE}?page=3": PAGE_1}
    times: list[float] = []

    def serve(request: Any) -> Any:
        times.append(clock())
        return _Response(request.full_url, _grid(pages[request.full_url], genre=True))

    # Another collector's request to the host has just finished and declared a 20-second delay.
    with web_door.admit(f"{HOST}/coming-soon", KIRKUS_DELAY, owner=object(), wait=clock.wait):
        pass
    finished = clock()

    result, sent = _probe_rows_run(tmp_path, monkeypatch, serve)

    assert (result["outcome"], result["reason_code"]) == ("accept", "ok")
    assert [method for _transport, method, _url in sent] == ["HEAD", "GET", "GET", "GET"]
    assert {transport for transport, _method, _url in sent} == {"no-redirect"}
    # The HEAD waited the larger delay after that request; every later request keeps the run's own delay.
    assert times[0] - finished == KIRKUS_DELAY
    assert [later - earlier for earlier, later in pairwise(times)] == [DELAY] * 3


@pytest.mark.parametrize("requested_before", [True, False], ids=["after another collector", "host nobody requested"])
def test_the_probe_of_a_source_without_a_run_waits_the_delay_another_collector_declared(
    requested_before: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The rule changed in #1389, deliberately (#658): before the Web Door the probe of a source without a
    # declared run sent its HEAD at once, even right after another collector's request to the same host.
    # Its HEAD and GET now go through the door (web_door.send), which keeps the pause another collector
    # declared there, as every request to a host must (PRD #1386, approved by the Developer on 2026-12-08).
    # The seam is the door's transport, so the test crosses the door instead of replacing a step above it.
    clock = _VirtualClock()
    monkeypatch.setattr(host_pacing, "clock", clock)
    monkeypatch.setattr(list_page_run, "default_pause", clock.wait)
    if requested_before:
        with web_door.admit(f"{HOST}/coming-soon", KIRKUS_DELAY, owner=object(), wait=clock.wait):
            pass
    finished = clock()
    sent: list[tuple[float, str]] = []

    def transport(request: Any, timeout: float, handlers: Any = ()) -> Any:
        sent.append((clock(), request.get_method()))
        return _Response(request.full_url, _grid(PAGE_1, genre=True))

    monkeypatch.setattr(web_door, "transport", transport)
    run_source_candidate_probe(
        [BASE],
        ["Rows Best Nonfiction"],
        ["media/curated list"],
        entry_scope_selectors=[SCOPE],
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )

    # Neither its HEAD nor its GET follows a redirect (#1338): each is one request through the door.
    assert [method for _sent, method in sent] == ["HEAD", "GET"]
    waited = KIRKUS_DELAY if requested_before else 0.0
    # The HEAD waits the other collector's declared delay, or nothing; the GET follows it at once.
    assert [at - finished for at, _method in sent] == [waited, waited]


# 6. The scaffold keeps the declared entry scope (Issue #1314) -----------------


@pytest.mark.parametrize("page_run", [True, False])
def test_the_scaffold_writes_the_declared_entry_scope_of_an_exact_list(page_run: bool) -> None:
    from autoscout.source_scaffold import _source_entry
    from autoscout.source_scaffold import normalize_operator_metadata
    from tests.test_list_page_run import _onboarding_options

    options = {
        **_onboarding_options(),
        "lifecycle_note": "Probation for #1314; reversible.",
        "entry_scope_selector": SCOPE,
    }
    if not page_run:
        options = {key: value for key, value in options.items() if key not in _run_declaration()}

    entry = _source_entry(normalize_operator_metadata(options))

    assert entry["metadata_exact_book_list"] is True
    assert ("list_page_query_param" in entry) is page_run
    assert entry["entry_scope_selector"] == SCOPE

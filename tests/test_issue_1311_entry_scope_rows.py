"""Issue #1311: one declared entry scope laid out in several rows under one declared root.

The pages are synthetic, shaped after the Kirkus best-of page: rows of three
cards, each row in its own container, the containers siblings under one
section with a quick-view slot between them and a last, empty row. Each card
has a cover link and a title link to one review, a genre link and its author
link. The opener is a fake.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import autoscout.list_page_run as list_page_run
from autoscout.replay_fixtures import _render_capture_html
from autoscout.replay_fixtures import build_replay_fixture_pair
from autoscout.source_collectors.base import _validate_exact_book_list_mention
from autoscout.source_feasibility import EntrySample
from autoscout.source_feasibility import _marker_author
from autoscout.source_feasibility import evaluate_captured_source_evidence
from autoscout.source_feasibility import evaluate_source_feasibility
from autoscout.source_onboarding_policy import list_page_reprobe_arguments
from autoscout.source_page_identity import exact_book_list_mention_is_grounded
from autoscout.source_page_identity import parse_entry_scope
from autoscout.source_page_identity import ranking_mention_is_grounded
from autoscout.source_page_identity import server_rendered_entry_rows
from autoscout.source_probe import run_source_candidate_probe
from tests.door_fakes import DoorSeam

BASE = "https://lists.example.test/best-of/2026/nonfiction/books/"
HOST = "https://lists.example.test"
HEADING = "Best Nonfiction Books of the Year"
SCOPE = ".featured-book-review-sec > .container > .divider-bottom > .featured-review"
PATTERN = "^/book-reviews/"


SURNAMES = ["", *"Abbott Barlow Carver Dorsey Ellison Fowler Garner Holloway Ingram".split()]
SURNAMES += "Jarvis Keller Lawson Mercer Norris Oakley Pruitt Quinlan Rowe".split()


def _slug(number: int) -> str:
    return f"mara-{SURNAMES[number].lower()}"


def _book(number: int) -> tuple[str, str, str]:
    return (f"Book Number {number}", f"Mara {SURNAMES[number]}", f"{HOST}/book-reviews/{_slug(number)}/book-{number}/")


def _card(number: int, *, genre: bool) -> str:
    title, author, link = _book(number)
    path = link.removeprefix(HOST)
    genre_link = '<a href="/discover-books/nonfiction" class="card-title">NONFICTION</a>' if genre else ""
    return (
        '<div class="col-lg-4 col-sm-12 featured-review"><div class="card feature-review-card">'
        f'<div class="image-container"><a href="{path}"><img alt="{title}" src="/c{number}.jpg"></a></div>'
        f'<div class="card-body">{genre_link}'
        f'<div class="feature-content"><a href="{path}" class="card-text">Book Number {number}</a>'
        f'<span class="by-author">by <a href="/author/{_slug(number)}/">{author}</a></span>'
        "</div></div></div></div>"
    )


def _row(numbers: list[int], *, row_attrs: str = "", genre: bool = False) -> str:
    cards = "".join(_card(n, genre=genre) for n in numbers)
    return f'<div class="row divider-bottom"{row_attrs}>{cards}</div>'


def _page(body: str) -> str:
    return (
        f"<html><head><title>{HEADING}</title></head><body>"
        '<nav class="site-menu"><a href="/book-reviews/">Reviews</a>'
        '<a href="/book-reviews/menu-writer/menu-book/">Menu Book</a></nav>'
        '<div class="filters"><select name="genre"><option>Nonfiction</option><option>Fiction</option></select></div>'
        f"<h1>{HEADING}</h1>{body}"
        '<footer><a href="/book-reviews/footer-writer/footer-book/">Footer Book</a>'
        '<a href="/about/">About</a></footer></body></html>'
    )


def _section(rows: list[str]) -> str:
    containers = '<div class="htmx-quickview"></div>'.join(f'<div class="container">{row}</div>' for row in rows)
    return f'<div class="container-fluid featured-book-review-sec">{containers}<div class="htmx-quickview"></div></div>'


def _grid(numbers: list[int], *, genre: bool = False) -> str:
    """Rows of three cards, each row in its own container under one section, then an empty row."""
    rows = [_row(numbers[start : start + 3], genre=genre) for start in range(0, len(numbers), 3)]
    return _page(_section([*rows, _row([])]))


def _evidence(html: str, **extra: Any) -> dict[str, Any]:
    return {
        "source_url": BASE,
        "resolved_url": BASE,
        "head_status": 200,
        "get_status": 200,
        "html": html,
        "entry_scope_selector": SCOPE,
        **extra,
    }


def _evaluate(html: str, **kwargs: Any) -> Any:
    return evaluate_captured_source_evidence(_evidence(html), **kwargs)


def test_rows_under_one_declared_root_are_one_list_of_nine_books_in_order() -> None:
    html = _grid(list(range(1, 10)))

    assert parse_entry_scope(html, SCOPE).failure_cause is None
    verdict = _evaluate(html, sample_limit=None)
    assert (verdict.outcome, verdict.reason_code) == ("accept", "ok")
    assert verdict.detected_heading == HEADING
    assert verdict.bounded_entry_count == 9
    assert [(sample.title, sample.author, sample.url) for sample in verdict.samples] == [
        _book(number) for number in range(1, 10)
    ]


def test_rows_side_by_side_in_one_container_are_one_list() -> None:
    rows = "".join(_row([n, n + 1, n + 2]) for n in (1, 4, 7))
    html = _page(f'<div class="featured-book-review-sec"><div class="container">{rows}</div></div>')

    verdict = _evaluate(html, sample_limit=None)
    assert (verdict.outcome, verdict.bounded_entry_count) == ("accept", 9)


def test_menu_and_footer_book_review_links_outside_the_scope_are_not_entries() -> None:
    verdict = _evaluate(_grid(list(range(1, 10))), sample_limit=None)

    urls = {sample.url for sample in verdict.samples}
    assert f"{HOST}/book-reviews/menu-writer/menu-book/" not in urls
    assert f"{HOST}/book-reviews/footer-writer/footer-book/" not in urls


def test_two_declared_roots_are_ambiguous() -> None:
    html = _page(_section([_row([1, 2, 3])]) + _section([_row([4, 5, 6])]))

    assert parse_entry_scope(html, SCOPE).failure_cause == "entry_scope_ambiguous"
    verdict = _evaluate(html)
    assert (verdict.outcome, verdict.reason_code) == ("reject", "entry_scope_ambiguous")


def test_a_second_root_element_without_rows_still_makes_several_scopes_ambiguous() -> None:
    html = _page(_section([_row([1, 2, 3]), _row([4, 5, 6])]) + '<div class="featured-book-review-sec">Ad</div>')

    assert parse_entry_scope(html, SCOPE).failure_cause == "entry_scope_ambiguous"


def test_rows_reached_outside_the_declared_chain_are_not_entries() -> None:
    wrapped = f'<div class="wrapper"><div class="container">{_row([4, 5, 6])}</div></div>'
    html = _page(
        '<div class="featured-book-review-sec">'
        f'<div class="container">{_row([1, 2, 3])}</div>{wrapped}<div class="container">{_row([7, 8, 9])}</div></div>'
    )

    verdict = _evaluate(html, sample_limit=None)
    assert (verdict.outcome, verdict.bounded_entry_count) == ("accept", 6)
    assert [sample.url for sample in verdict.samples] == [_book(n)[2] for n in (1, 2, 3, 7, 8, 9)]


def test_a_two_part_selector_keeps_the_single_scope_rule() -> None:
    html = _grid(list(range(1, 10)))

    assert parse_entry_scope(html, ".divider-bottom > .featured-review").failure_cause == "entry_scope_ambiguous"


def test_a_hidden_row_refuses_the_scope() -> None:
    html = _page(_section([_row([1, 2, 3]), _row([4, 5, 6], row_attrs=' style="display:none"'), _row([7, 8, 9])]))

    verdict = _evaluate(html)
    assert (verdict.outcome, verdict.reason_code) == ("reject", "entry_scope_hidden")


def test_a_chrome_row_refuses_the_scope() -> None:
    html = _page(_section([_row([1, 2, 3]), _row([4, 5, 6], row_attrs=' role="navigation"')]))

    verdict = _evaluate(html)
    assert (verdict.outcome, verdict.reason_code) == ("reject", "entry_scope_chrome")


def test_an_empty_row_is_judged_with_the_others() -> None:
    verdict = _evaluate(_page(_section([_row([1, 2, 3]), _row([])])), sample_limit=None)

    assert (verdict.outcome, verdict.bounded_entry_count) == ("accept", 3)


def test_rows_with_no_visible_entry_have_no_candidate_entries() -> None:
    html = '<div class="wrap"><div class="ranking">Row text</div><div class="ranking">More text</div></div>'

    assert (
        parse_entry_scope(html, ".wrap > .ranking > .ranking-row").failure_cause == "entry_scope_no_candidate_entries"
    )


def test_ranking_grounding_reads_the_rows_of_every_scope_in_order() -> None:
    html = (
        '<h1>Weekly ranking</h1><div class="wrap">'
        '<div class="ranking"><div class="ranking-row">1 Book One Jane Author ISBN 978-1-111</div></div>'
        '<div class="ranking"><div class="ranking-row">2 Book Two John Writer ISBN 978-1-222</div></div>'
        "</div>Source: Nielsen BookScan week 2026-08-17"
    )
    selector = ".wrap > .ranking > .ranking-row"

    assert server_rendered_entry_rows(html, selector) == [
        "1 Book One Jane Author ISBN 978-1-111",
        "2 Book Two John Writer ISBN 978-1-222",
    ]
    assert ranking_mention_is_grounded(
        html,
        title="Book Two",
        primary_author="John Writer",
        isbn="978-1-222",
        current_rank="2",
        source_week="2026-08-17",
        entry_scope_selector=selector,
        ranking_source_statement="Source: Nielsen BookScan",
    )


def test_a_genre_link_beside_the_title_keeps_the_entry_shape_refusal_without_a_declared_pattern() -> None:
    verdict = _evaluate(_grid(list(range(1, 10)), genre=True))

    assert (verdict.outcome, verdict.reason_code) == ("reject", "entry_shape")


def test_the_declared_book_link_pattern_leaves_genre_links_out_of_an_entry() -> None:
    verdict = evaluate_captured_source_evidence(
        _evidence(_grid(list(range(1, 10)), genre=True), list_page_book_link_pattern=PATTERN), sample_limit=None
    )

    assert (verdict.outcome, verdict.reason_code, verdict.bounded_entry_count) == ("accept", "ok", 9)
    assert [(sample.title, sample.author, sample.url) for sample in verdict.samples] == [
        _book(number) for number in range(1, 10)
    ]


def test_a_source_that_declares_the_pattern_hands_it_to_the_evaluator() -> None:
    html = _grid(list(range(1, 10)), genre=True)
    source = {"url": BASE, "contract_family": "exact-book-list", "entry_scope_selector": SCOPE}

    undeclared = evaluate_source_feasibility(source, _evidence(html))
    declared = evaluate_source_feasibility({**source, "list_page_book_link_pattern": PATTERN}, _evidence(html))

    assert undeclared.reason_code == "entry_shape"
    assert (declared.outcome, declared.bounded_entry_count) == ("accept", 9)


def test_a_book_link_pattern_that_matches_no_link_of_an_entry_leaves_it_unlinked() -> None:
    verdict = evaluate_captured_source_evidence(
        _evidence(_grid([1, 2, 3], genre=True), list_page_book_link_pattern="^/reviews/")
    )

    assert (verdict.outcome, verdict.reason_code) == ("reject", "entry_scope_unlinked_entries")


def test_a_book_link_on_another_host_is_not_book_level() -> None:
    html = _grid([1, 2, 3], genre=True).replace(
        'href="/book-reviews/', 'href="https://mirror.example.test/book-reviews/'
    )

    verdict = evaluate_captured_source_evidence(_evidence(html, list_page_book_link_pattern=PATTERN))
    assert (verdict.outcome, verdict.reason_code) == ("reject", "entry_scope_unlinked_entries")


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


PAGES = {BASE: list(range(1, 10)), f"{BASE}?page=2": list(range(10, 19)), f"{BASE}?page=3": list(range(1, 10))}
# The list ends on page 3: no cards, while its menu and footer still link reviews.
PAGES_ENDING_EMPTY = {**PAGES, f"{BASE}?page=3": []}


def _opener(request: Any, timeout: float = 0.0) -> _Response:
    return _Response(request.full_url, _grid(PAGES[request.full_url], genre=True))


def _opener_ending_empty(request: Any, timeout: float = 0.0) -> _Response:
    return _Response(request.full_url, _grid(PAGES_ENDING_EMPTY[request.full_url], genre=True))


def _probe_rows_run(tmp_path: Path, opener: Any) -> dict[str, Any]:
    """Probe the paged rows list with *opener*; return the accepted capture's evidence."""
    metadata = {
        "list_page_query_param": "page",
        "list_page_max_pages": 4,
        "list_page_request_delay_seconds": 10,
        "list_page_book_link_pattern": PATTERN,
    }
    with pytest.MonkeyPatch.context() as patch:
        DoorSeam(patch).opener(opener)
        report, _exit_code = run_source_candidate_probe(
            [BASE],
            ["Rows Best Nonfiction"],
            ["media/curated list"],
            entry_scope_selectors=[SCOPE],
            contract_metadata=[metadata],
            keep_captures=tmp_path / "captures",
            ledger_path=tmp_path / "ledger.json",
            feasibility_dir=tmp_path / "drafts",
        )
    (result,) = report["candidates"]
    assert (result["outcome"], result["reason_code"], result["bounded_entry_count"]) == ("accept", "ok", 9)
    (capture_file,) = (tmp_path / "captures").iterdir()
    evidence: dict[str, Any] = json.loads(capture_file.read_text(encoding="utf-8"))
    return evidence


def test_the_probe_and_the_replay_fixture_read_the_rows_of_every_page_by_the_declared_pattern(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(list_page_run, "default_pause", lambda _seconds: None)
    evidence = _probe_rows_run(tmp_path, _opener)
    assert evidence["list_page_run_end"] == {"stop_page": 3, "stop_kind": "wrap"}

    pair = build_replay_fixture_pair(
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

    (page_2,) = pair.page["list_pages"]
    assert [_book(number)[2].removeprefix(HOST) in page_2["html"] for number in range(10, 19)] == [True] * 9
    assert "footer-book" not in page_2["html"]
    assert "discover-books" not in page_2["html"]


def test_a_page_with_no_cards_ends_the_run_as_empty_although_its_menu_and_footer_link_reviews(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(list_page_run, "default_pause", lambda _seconds: None)
    last_page = _grid([], genre=True)
    assert "/book-reviews/menu-writer/menu-book/" in last_page
    assert "/book-reviews/footer-writer/footer-book/" in last_page

    evidence = _probe_rows_run(tmp_path, _opener_ending_empty)

    assert evidence["list_page_run_end"] == {"stop_page": 3, "stop_kind": "empty"}
    assert [page["page_number"] for page in evidence["list_pages"]] == [2]


def test_the_page_run_reads_book_links_only_inside_the_declared_entry_rows() -> None:
    source = {
        "url": BASE,
        "metadata_exact_book_list": True,
        "expected_page_heading": HEADING,
        "entry_scope_selector": SCOPE,
        "list_page_query_param": "page",
        "list_page_max_pages": 4,
        "list_page_request_delay_seconds": 10,
        "list_page_book_link_pattern": PATTERN,
    }
    run = list_page_run.ListPageRun.from_source(source)
    assert run is not None

    assert run.book_links(_grid([1, 2, 3], genre=True), BASE) == tuple(_book(n)[2] for n in (1, 2, 3))
    assert run.book_links(_grid([], genre=True), f"{BASE}?page=3") == ()
    assert run.book_links(_page("<p>No books.</p>"), f"{BASE}?page=3") == ()
    ambiguous = _page(_section([_row([1, 2, 3])]) + _section([_row([4, 5, 6])]))
    with pytest.raises(list_page_run.ListPageRunError) as raised:
        run.book_links(ambiguous, f"{BASE}?page=2")
    assert raised.value.reason_code == list_page_run.FAILURE_PAGE_IDENTITY


# Lead decision 3: after an explicit author marker the author ends at the first
# ";" or the word "with"; what follows names a secondary contributor.
AUTHOR_LINES_WITH_SECONDARY_CONTRIBUTORS = [
    ("by Kai Bird with Susan Goldmark", "Kai Bird"),
    (
        "by Marzio G. Mian ; translated by Elettra Pauletto ; photographed by Alessandro Cosmelli",
        "Marzio G. Mian",
    ),
    ("by Liza Minnelli with Michael Feinstein , Josh Getlin & Heidi Evans", "Liza Minnelli"),
    ("by Gisèle Pelicot with Judith Perrignon ; translated by Natasha Lehrer & Ruth Diver", "Gisèle Pelicot"),
    ("by Tony Shalhoub with Josie Adams", "Tony Shalhoub"),
]


def _grid_with_author_span_of_book_2(author_span: str) -> str:
    html = _grid([1, 2, 3])
    original = f'<span class="by-author">by <a href="/author/{_slug(2)}/">{_book(2)[1]}</a></span>'
    assert original in html
    return html.replace(original, f'<span class="by-author">{author_span}</span>')


def _authors(html: str) -> list[str]:
    verdict = _evaluate(html, sample_limit=None)
    assert (verdict.outcome, verdict.reason_code) == ("accept", "ok")
    return [sample.author for sample in verdict.samples]


@pytest.mark.parametrize(("line", "author"), AUTHOR_LINES_WITH_SECONDARY_CONTRIBUTORS)
def test_a_marked_author_line_ends_before_its_secondary_contributor(line: str, author: str) -> None:
    html = _grid_with_author_span_of_book_2(line)

    assert _authors(html) == [_book(1)[1], author, _book(3)[1]]


def test_linked_contributors_after_the_marked_author_are_dropped() -> None:
    span = (
        'by <a href="/author/kai-bird/">Kai Bird</a> with <a href="/author/susan-goldmark/">Susan Goldmark</a>'
        ' ; translated by <a href="/author/ruth-diver/">Ruth Diver</a>'
    )

    assert _authors(_grid_with_author_span_of_book_2(span))[1] == "Kai Bird"


@pytest.mark.parametrize(
    "line",
    [
        "By: Powerful exploration with friends",
        "by ; translated by Elettra Pauletto",
        "by with Susan Goldmark",
        "Kai Bird with Susan Goldmark",
        "By: made with care",
    ],
)
def test_a_line_with_no_grounded_primary_author_before_the_cut_has_no_author(line: str) -> None:
    verdict = _evaluate(_grid_with_author_span_of_book_2(line))

    assert (verdict.outcome, verdict.reason_code) == ("reject", "entry_scope_missing_authors")


@pytest.mark.parametrize(
    ("line", "author"),
    [
        ("By: made with care", ""),
        ("By: Anna With-Sørensen", "Anna With-Sørensen"),
        ("by Anna With-Sørensen with Ola Berg", "Anna With-Sørensen"),
        ("by Анна Петрова with Борис Иванов", "Анна Петрова"),
    ],
)
def test_with_ends_a_marked_author_only_as_a_word_of_its_own_before_a_grounded_name(line: str, author: str) -> None:
    assert _marker_author(line) == author


# Codex review round 3, finding 4: "with" cuts only before a grounded name of two words or more.
@pytest.mark.parametrize("line", ["By: Made With Care", "By: Made With Love ; translated", "by Mara Abbott With Care"])
def test_with_before_a_capitalised_word_that_is_no_contributor_name_cuts_nothing(line: str) -> None:
    assert _marker_author(line) == ""
    verdict = _evaluate(_grid_with_author_span_of_book_2(line))
    assert (verdict.outcome, verdict.reason_code) == ("reject", "entry_scope_missing_authors")


@pytest.mark.parametrize(("line", "author"), AUTHOR_LINES_WITH_SECONDARY_CONTRIBUTORS)
def test_every_kirkus_author_line_keeps_its_primary_author(line: str, author: str) -> None:
    assert _marker_author(line) == author


def test_a_contributor_list_with_a_space_before_its_comma_is_still_a_contributor_list() -> None:
    assert _marker_author("by Liza Minnelli with Michael Feinstein , Josh Getlin & Heidi Evans") == "Liza Minnelli"
    assert _marker_author("by Liza Minnelli with Michael Feinstein, Josh Getlin & Heidi Evans") == "Liza Minnelli"
    assert _marker_author("by Liza Minnelli with Michael , Josh & Heidi") == ""


def test_a_hyphenated_name_with_with_stays_the_whole_author() -> None:
    assert _authors(_grid_with_author_span_of_book_2("By: Anna With-Sørensen"))[1] == "Anna With-Sørensen"


# Codex review round 2, finding 1: exact-list grounding reads the declared entry rows.
def _card_with_author_line(number: int, author_line: str) -> str:
    title, _author, link = _book(number)
    return (
        '<div class="col-lg-4 featured-review"><div class="card-body">'
        f'<a href="{link.removeprefix(HOST)}" class="card-text">{title}</a>{author_line}</div></div>'
    )


def _two_cards_the_second_without_an_author() -> str:
    """Two adjacent cards: the first with an unlinked author line, the second with none."""
    cards = _card_with_author_line(1, f'<span class="by-author">by {_book(1)[1]}</span>') + _card_with_author_line(
        2, ""
    )
    return _page(_section([f'<div class="row divider-bottom">{cards}</div>']))


def _grounded(html: str, number: int, author: str, entry_scope_selector: str = "") -> bool:
    return exact_book_list_mention_is_grounded(
        html,
        BASE,
        title=_book(number)[0],
        authors=[author],
        evidence_url=_book(number)[2],
        entry_scope_selector=entry_scope_selector,
    )


def _scoped_source() -> dict[str, Any]:
    return {
        "url": BASE,
        "metadata_exact_book_list": True,
        "family": "media/curated list",
        "language": "en",
        "entry_scope_selector": SCOPE,
    }


def _scoped_mention(number: int, author: str) -> dict[str, Any]:
    title, _author, link = _book(number)
    return {
        "title": title,
        "primary_authors": [author],
        "source_url": BASE,
        "evidence_url": link,
        "signal_type": "media/curated list",
        "english_title": title,
        "search_translation": "Книга",
        "author_transliteration_note": "Автор",
    }


def test_a_scoped_card_without_an_author_never_grounds_against_the_previous_cards_author_on_the_live_page() -> None:
    html = _two_cards_the_second_without_an_author()
    first_author = _book(1)[1]
    # Read flat, the first card's author line sits in the second card's window.
    assert _grounded(html, 2, first_author)

    assert _grounded(html, 1, first_author, SCOPE)
    assert not _grounded(html, 2, first_author, SCOPE)

    source = _scoped_source()
    page = {"source_page": BASE, "html": html}
    first, second = _scoped_mention(1, first_author), _scoped_mention(2, first_author)
    assert _validate_exact_book_list_mention(first, first, source, page) == ""
    assert "not grounded" in _validate_exact_book_list_mention(second, second, source, page)


def test_a_scoped_card_without_an_author_never_grounds_against_the_previous_cards_author_on_the_replayed_page() -> None:
    first, second = _book(1), _book(2)
    html = _render_capture_html(
        HEADING,
        (EntrySample(first[0], first[1], first[2]), EntrySample(second[0], "", second[2])),
        contract_family="exact-book-list",
        contract_metadata={"entry_scope_selector": SCOPE},
    )
    # One declared entry row per replayed entry, as on the live page.
    assert len(server_rendered_entry_rows(html, SCOPE)) == 2
    assert _grounded(html, 2, first[1])

    assert _grounded(html, 1, first[1], SCOPE)
    assert not _grounded(html, 2, first[1], SCOPE)


def test_a_card_whose_author_is_a_link_grounds_only_in_its_declared_entry_row() -> None:
    html = _grid([1, 2, 3], genre=True)
    # Read flat, a linked author is cut off from its title by the link itself.
    assert not _grounded(html, 1, _book(1)[1])

    assert [_grounded(html, number, _book(number)[1], SCOPE) for number in (1, 2, 3)] == [True] * 3
    assert not _grounded(html, 2, _book(1)[1], SCOPE)


def test_a_refused_scope_grounds_nothing() -> None:
    html = _page(_section([_row([1, 2, 3])]) + _section([_row([4, 5, 6])]))
    assert parse_entry_scope(html, SCOPE).failure_cause == "entry_scope_ambiguous"

    assert not _grounded(html, 1, _book(1)[1], SCOPE)


# Codex review round 2, finding 2: the probe and a scoped page run judge book links by one predicate.
def _with_read_more_link(html: str) -> str:
    """Add a "Read more" link under the book-review path to the first card."""
    marker = '<span class="by-author">'
    return html.replace(marker, '<a href="/book-reviews/editors-picks/">Read more</a>' + marker, 1)


def _opener_wrapping_with_read_more(request: Any, timeout: float = 0.0) -> _Response:
    if request.full_url == f"{BASE}?page=3":
        return _Response(request.full_url, _with_read_more_link(_grid(PAGES[BASE], genre=True)))
    return _opener(request, timeout)


def test_a_read_more_link_under_the_book_path_is_no_new_book_of_a_scoped_page_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = list_page_run.ListPageRun.from_source(
        {
            "url": BASE,
            "metadata_exact_book_list": True,
            "expected_page_heading": HEADING,
            "entry_scope_selector": SCOPE,
            "list_page_query_param": "page",
            "list_page_max_pages": 4,
            "list_page_request_delay_seconds": 10,
            "list_page_book_link_pattern": PATTERN,
        }
    )
    assert run is not None
    wrapped = _with_read_more_link(_grid(PAGES[BASE], genre=True))
    assert "/book-reviews/editors-picks/" in wrapped
    assert run.book_links(wrapped, f"{BASE}?page=3") == run.book_links(_grid(PAGES[BASE], genre=True), BASE)

    monkeypatch.setattr(list_page_run, "default_pause", lambda _seconds: None)
    evidence = _probe_rows_run(tmp_path, _opener_wrapping_with_read_more)
    assert evidence["list_page_run_end"] == {"stop_page": 3, "stop_kind": "wrap"}


# Codex review round 2, finding 3: a page run bounds its links by a section or by entry rows, never both.
def _run_declaration() -> dict[str, Any]:
    return {
        "list_page_query_param": "page",
        "list_page_max_pages": 4,
        "list_page_request_delay_seconds": 10,
        "list_page_book_link_pattern": PATTERN,
    }


def test_a_page_run_that_declares_both_a_section_and_an_entry_scope_is_refused() -> None:
    source = {
        "url": BASE,
        "metadata_exact_book_list": True,
        "expected_page_heading": HEADING,
        **_run_declaration(),
        "entry_section_heading": HEADING,
        "entry_scope_selector": SCOPE,
    }
    reason = "reads entry_section_heading or entry_scope_selector, not both"

    assert reason in list_page_run.validate_list_page_run_declaration(source)
    assert list_page_run.validate_list_page_run_declaration({**source, "entry_section_heading": ""}) == ""
    with pytest.raises(list_page_run.ListPageRunError, match=reason):
        list_page_run.ListPageRun.from_source(source)


def test_the_probe_refuses_a_section_beside_its_entry_scope_flag_before_any_request(
    door_seam: DoorSeam, tmp_path: Path
) -> None:
    def no_request(request: Any, timeout: float = 0.0) -> _Response:
        raise AssertionError(f"unexpected request {request.full_url}")

    with pytest.raises(ValueError, match="not both"):
        door_seam.opener(no_request)
        run_source_candidate_probe(
            [BASE],
            ["Rows Best Nonfiction"],
            ["media/curated list"],
            entry_scope_selectors=[SCOPE],
            contract_metadata=[{**_run_declaration(), "entry_section_heading": HEADING}],
            keep_captures=tmp_path / "captures",
            ledger_path=tmp_path / "ledger.json",
            feasibility_dir=tmp_path / "drafts",
        )
    assert not (tmp_path / "ledger.json").exists()


# Codex review round 3, finding 1: a wrapper the heading and the entry rows share is one element.
LISTING_TITLE = ".listing > .heading"
LISTING_SCOPE = ".listing > .card"


def _listing_card(number: int) -> str:
    title, author, link = _book(number)
    return f'<div class="card"><a href="{link.removeprefix(HOST)}">{title}</a><span>by {author}</span></div>'


def _listing_page(numbers: list[int]) -> str:
    cards = "".join(_listing_card(number) for number in numbers)
    return _page(f'<div class="listing"><h2 class="heading">{HEADING}</h2>{cards}</div>')


def test_the_replayed_page_renders_the_wrapper_shared_by_the_heading_and_the_entries_once() -> None:
    samples = tuple(EntrySample(*_book(number)) for number in (1, 2, 3))
    html = _render_capture_html(
        HEADING,
        samples,
        contract_family="exact-book-list",
        contract_metadata={"visible_title_selector": LISTING_TITLE, "entry_scope_selector": LISTING_SCOPE},
    )

    assert html.count('class="listing"') == 1
    assert parse_entry_scope(html, LISTING_SCOPE).failure_cause is None
    assert len(server_rendered_entry_rows(html, LISTING_SCOPE)) == 3
    assert [_grounded(html, number, _book(number)[1], LISTING_SCOPE) for number in (1, 2, 3)] == [True] * 3
    verdict = evaluate_captured_source_evidence(
        _evidence(html, visible_title_selector=LISTING_TITLE, entry_scope_selector=LISTING_SCOPE), sample_limit=None
    )
    assert (verdict.outcome, verdict.reason_code, verdict.detected_heading) == ("accept", "ok", HEADING)


def test_a_live_page_whose_heading_and_entries_share_one_wrapper_builds_its_replay_fixture(
    door_seam: DoorSeam, tmp_path: Path
) -> None:
    def opener(request: Any, timeout: float = 0.0) -> _Response:
        return _Response(request.full_url, _listing_page(list(range(1, 10))))

    door_seam.opener(opener)
    report, _exit_code = run_source_candidate_probe(
        [BASE],
        ["Listing Best Nonfiction"],
        ["media/curated list"],
        visible_title_selectors=[LISTING_TITLE],
        entry_scope_selectors=[LISTING_SCOPE],
        keep_captures=tmp_path / "captures",
        ledger_path=tmp_path / "ledger.json",
        feasibility_dir=tmp_path / "drafts",
    )
    (result,) = report["candidates"]
    assert (result["outcome"], result["reason_code"], result["bounded_entry_count"]) == ("accept", "ok", 9)
    (capture_file,) = (tmp_path / "captures").iterdir()
    evidence = json.loads(capture_file.read_text(encoding="utf-8"))

    pair = build_replay_fixture_pair(
        BASE,
        "listing-best-nonfiction",
        evidence,
        signal_strength="major media list",
        candidate_category="adult nonfiction",
        # Onboarding hands the fixture build the source's declared selectors.
        contract_metadata={"visible_title_selector": LISTING_TITLE, "entry_scope_selector": LISTING_SCOPE},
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

    assert pair.page["html"].count('class="listing"') == 1
    assert parse_entry_scope(pair.page["html"], LISTING_SCOPE).failure_cause is None


# Codex review round 3, finding 2: scoped grounding reads only the links the probe reads as books.
def test_a_read_more_link_in_a_card_never_grounds_a_mention_of_its_own() -> None:
    html = _with_read_more_link(_grid([1, 2, 3], genre=True))
    read_more = f"{HOST}/book-reviews/editors-picks/"

    def grounded(title: str, evidence_url: str) -> bool:
        return exact_book_list_mention_is_grounded(
            html, BASE, title=title, authors=[_book(1)[1]], evidence_url=evidence_url, entry_scope_selector=SCOPE
        )

    assert not grounded("Read more", read_more)
    assert grounded(_book(1)[0], _book(1)[2])


# Codex review round 3, finding 3: the re-probe command keeps the declared entry rows.
def test_the_reprobe_command_keeps_the_declared_entry_scope_selector() -> None:
    values = {"url": BASE, **_run_declaration(), "entry_scope_selector": SCOPE}

    arguments = list_page_reprobe_arguments(values)

    assert arguments[-2:] == ["--entry-scope-selector", SCOPE]
    assert arguments[arguments.index("--list-page-book-link-pattern") + 1] == PATTERN
    assert "--entry-scope-selector" not in list_page_reprobe_arguments({**values, "entry_scope_selector": ""})

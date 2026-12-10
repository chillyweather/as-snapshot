"""Issue #1207: one source's per-book link joins two author readings of one title."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autoscout.candidate_identity import KeyedHistory
from autoscout.candidate_identity import candidate_id_for
from autoscout.candidate_identity import empty_alias_table
from autoscout.candidate_identity import resolve_history_match
from autoscout.candidate_identity import resolve_linked_history_match
from autoscout.config import load_validated_config
from autoscout.evidence_links import SAME_EVIDENCE_URL_SIGNAL
from autoscout.evidence_links import PerBookLinks
from autoscout.evidence_links import link_names_title
from autoscout.evidence_links import source_list_urls
from autoscout.identity import normalize_work_title
from autoscout.pipeline import build_scouting_candidates
from autoscout.pipeline import update_candidate_history_snapshots
from autoscout.probable_duplicates import PROBABLE_DUPLICATE
from autoscout.probable_duplicates import probable_duplicate_pairs
from autoscout.source_collectors import agent_extraction_mentions_from_response
from autoscout.source_mentions import SourceMention

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "issue-1207-bookpage-two-readings"
CAPTURE_NAME = "codex-capture-bookpage-nonfiction-6c3244f3.json"
EXTRACTION_NAME = "bookpage-nonfiction-6c3244f3-codex-extraction.json"
KINSELLA_DAY = "2026-11-20"
LONELY_PLANET_DAY = "2026-11-21"
HIKE_TITLE = normalize_work_title("Don't Hike Naked in Switzerland")
REVIEW_URL = "https://www.bookpage.com/reviews/dont-hike-naked-switzerland-patrick-kinsella-review/"
LIST_URL = "https://www.bookpage.com/genres/nonfiction/"
SOURCE = "BookPage Nonfiction"


def _config_sources() -> list[dict[str, Any]]:
    return load_validated_config(ROOT / "configs/current-weekly-pilot.json")["sources"]


def _bookpage_source() -> dict[str, Any]:
    return next(source for source in _config_sources() if source["name"] == SOURCE)


def _day_mentions(day: str) -> list[dict[str, Any]]:
    """The day's extraction replayed through the #850 author check and the collector mention."""
    page = json.loads((FIXTURES / day / CAPTURE_NAME).read_text(encoding="utf-8"))
    entries = json.loads((FIXTURES / day / EXTRACTION_NAME).read_text(encoding="utf-8"))["entries"]
    source = _bookpage_source()
    mentions, dropped = agent_extraction_mentions_from_response(
        page, {"mentions": entries}, source, day, collector_kind="codex-extraction"
    )
    assert dropped == []
    return [SourceMention.from_collector(source, mention, day).to_dict() for mention in mentions]


def _run(
    mentions: list[dict[str, Any]],
    day: str,
    history: list[dict[str, Any]],
    aliases: dict[str, Any],
    list_urls: frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """One weekly run's identity steps: build the candidates, then snapshot them into history."""
    candidates, _exclusions = build_scouting_candidates(
        mentions,
        day,
        candidate_history=history,
        candidate_identity_aliases=aliases,
        source_list_urls=source_list_urls(_config_sources()) if list_urls is None else list_urls,
    )
    return update_candidate_history_snapshots(history, candidates, day, candidate_identity_aliases=aliases)


def _replay(*days: str) -> list[dict[str, Any]]:
    history: list[dict[str, Any]] = []
    aliases = empty_alias_table()
    for day in days:
        history = _run(_day_mentions(day), day, history, aliases)
    return history


def _titled(history: list[dict[str, Any]], title: str) -> list[dict[str, Any]]:
    return [record for record in history if normalize_work_title(str(record.get("title", ""))) == title]


def _bookpage_note(record: dict[str, Any]) -> str:
    (entry,) = [entry for entry in record["source_evidence"] if entry["source_name"] == SOURCE]
    return str(entry["evidence_note"])


def test_both_bookpage_readings_replayed_in_order_make_one_candidate_by_kinsella() -> None:
    history = _replay(KINSELLA_DAY, LONELY_PLANET_DAY)

    (hike,) = _titled(history, HIKE_TITLE)
    assert hike["primary_authors"] == ["Patrick Kinsella"]
    assert "Lonely Planet" in _bookpage_note(hike)
    # The other books of the two pages stay one Candidate each.
    titles = [normalize_work_title(str(record["title"])) for record in history]
    assert len(titles) == len(set(titles)) == 12


def test_the_brand_read_first_still_gives_one_candidate_by_kinsella() -> None:
    history = _replay(LONELY_PLANET_DAY, KINSELLA_DAY)

    (hike,) = _titled(history, HIKE_TITLE)
    assert hike["primary_authors"] == ["Patrick Kinsella"]
    assert "Lonely Planet" in _bookpage_note(hike)


def test_both_readings_in_one_run_stay_two_rows_of_that_run() -> None:
    # Rows of one run that share only a link stay apart, as #434 and #451
    # require; the per-book link joins a row to Candidate History only.
    hike_rows = [
        mention
        for day in (LONELY_PLANET_DAY, KINSELLA_DAY)
        for mention in _day_mentions(day)
        if normalize_work_title(mention["title"]) == HIKE_TITLE
    ]
    candidates, _exclusions = build_scouting_candidates(
        hike_rows, KINSELLA_DAY, source_list_urls=source_list_urls(_config_sources())
    )

    assert sorted(candidate.data["primary_authors"] for candidate in candidates) == [
        ["Lonely Planet"],
        ["Patrick Kinsella"],
    ]


BOOK_URL = "https://www.bookpage.com/reviews/home-fires-ann-lee-review/"


def test_a_reading_without_an_author_joins_nothing() -> None:
    aliases = empty_alias_table()
    history = _run(
        [_mention("Home Fires", ["Ann Lee"], BOOK_URL, BOOK_URL)], "2026-11-20", [], aliases, list_urls=frozenset()
    )
    history = _run(
        [_mention("Home Fires", [], BOOK_URL, BOOK_URL)], "2026-11-21", history, aliases, list_urls=frozenset()
    )

    assert _authors_by_record(history) == [[], ["Ann Lee"]]


def _mention(title: str, authors: list[str], evidence_url: str, source_url: str = "") -> dict[str, Any]:
    return {
        "title": title,
        "primary_authors": authors,
        "source_name": SOURCE,
        "source_family": "media/curated list",
        "signal_type": "media/curated list",
        "signal_strength": "minor mention",
        "source_url": source_url,
        "evidence_url": evidence_url,
        "evidence_note": "Listed on the page.",
        "candidate_category": "adult nonfiction",
    }


def _authors_by_record(history: list[dict[str, Any]]) -> list[list[str]]:
    return sorted(record["primary_authors"] for record in history)


def test_two_books_sharing_only_the_configured_list_url_stay_two() -> None:
    # The URL names the title, so only its being a configured list page keeps the books apart.
    first = _mention("Home Fires", ["Ann Lee"], BOOK_URL, BOOK_URL)
    second = _mention("Home Fires", ["Bo Chen"], BOOK_URL, BOOK_URL)
    aliases = empty_alias_table()

    history = _run([first], "2026-11-20", [], aliases, list_urls=frozenset({BOOK_URL}))
    history = _run([second], "2026-11-21", history, aliases, list_urls=frozenset({BOOK_URL}))
    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


def test_a_link_another_title_carries_joins_nothing_without_the_config() -> None:
    other_url = "https://lists.example.com/home-fires-and-garden-path/"
    aliases = empty_alias_table()
    history = _run(
        [_mention("Home Fires", ["Ann Lee"], other_url), _mention("Garden Path", ["Cy Park"], other_url)],
        "2026-11-20",
        [],
        aliases,
        list_urls=frozenset(),
    )
    history = _run(
        [_mention("Home Fires", ["Bo Chen"], other_url)], "2026-11-21", history, aliases, list_urls=frozenset()
    )

    assert sorted(record["primary_authors"] for record in _titled(history, "home fires")) == [["Ann Lee"], ["Bo Chen"]]


def test_blank_evidence_urls_join_nothing() -> None:
    aliases = empty_alias_table()
    history = _run([_mention("Home", ["Ann Lee"], "")], "2026-11-20", [], aliases)
    history = _run([_mention("Home", ["Bo Chen"], "")], "2026-11-21", history, aliases)
    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


def _stored(identity_key: str, title: str, authors: list[str], evidence_url: str, note: str) -> dict[str, Any]:
    return {
        "identity_key": identity_key,
        "title": title,
        "primary_authors": authors,
        "first_seen_date": "2026-11-20",
        "last_seen_date": "2026-11-21",
        "source_evidence": [
            {
                "source_name": SOURCE,
                "source_url": evidence_url,
                "evidence_url": evidence_url,
                "evidence_note": note,
            }
        ],
    }


UNNAMED_URL = BOOK_URL.replace("-ann-lee", "")


def test_two_stored_records_on_one_link_leave_a_new_reading_unmatched() -> None:
    history = [
        {
            **_stored("home fires|ann lee", "Home Fires", ["Ann Lee"], UNNAMED_URL, ""),
            "candidate_id": candidate_id_for("home fires|ann lee"),
        },
        {
            **_stored("home fires|bo chen", "Home Fires", ["Bo Chen"], UNNAMED_URL, ""),
            "candidate_id": candidate_id_for("home fires|bo chen"),
        },
    ]

    history = _run(
        [_mention("Home Fires", ["Cy Park"], UNNAMED_URL, UNNAMED_URL)],
        "2026-11-21",
        history,
        empty_alias_table(),
        list_urls=frozenset(),
    )

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"], ["Cy Park"]]


def test_probable_duplicates_lists_the_stored_pair_with_same_evidence_url() -> None:
    history = [
        _stored(
            "don t hike naked in switzerland|patrick kinsella",
            "Don’t Hike Naked in Switzerland",
            ["Patrick Kinsella"],
            REVIEW_URL,
            "BookPage nonfiction review entry; travel guide with practical cultural advice.",
        ),
        _stored(
            "don t hike naked in switzerland|lonely planet",
            "Don't Hike Naked in Switzerland",
            ["Lonely Planet"],
            REVIEW_URL,
            "указывает Lonely Planet как автора или издательский бренд",
        ),
        # Another BookPage review, so the review URL is not the only link of the source.
        _stored("trash|simon pare poupart", "Trash!", ["Simon Paré-Poupart"], LIST_URL + "trash/", ""),
    ]

    report = probable_duplicate_pairs(history, empty_alias_table())

    (pair,) = report["pairs"]
    assert pair["kind"] == PROBABLE_DUPLICATE
    assert pair["signals"] == [SAME_EVIDENCE_URL_SIGNAL]
    assert sorted(pair["correction_draft"]["source_identity_keys"]) == sorted(
        record["identity_key"] for record in history[:2]
    )
    assert report["author_disagreements"] == []


def test_a_same_title_pair_without_a_shared_book_link_stays_an_author_disagreement() -> None:
    history = [
        _stored("home|ann lee", "Home", ["Ann Lee"], "https://www.bookpage.com/reviews/home-ann-lee/", ""),
        _stored("home|bo chen", "Home", ["Bo Chen"], "https://www.bookpage.com/reviews/home-bo-chen/", ""),
        _stored("garden|cy park", "Garden", ["Cy Park"], LIST_URL, ""),
        _stored("garden|dee fox", "Garden", ["Dee Fox"], LIST_URL, ""),
        _stored("field|eve ross", "Field", ["Eve Ross"], LIST_URL, ""),
    ]

    report = probable_duplicate_pairs(history, empty_alias_table())

    assert report["pairs"] == []
    assert sorted(item["normalized_title"] for item in report["author_disagreements"]) == ["garden", "home"]


# ── A link is per-book only when its path names the title ──────────────────


def _two_runs(first: dict[str, Any], second: dict[str, Any], *, reject_first: bool = False) -> list[dict[str, Any]]:
    aliases = empty_alias_table()
    history = _run([first], "2026-11-20", [], aliases, list_urls=frozenset())
    if reject_first:
        (stored,) = history
        stored["editor_status"] = "reject"
    return _run([second], "2026-11-21", history, aliases, list_urls=frozenset())


def test_a_roundup_page_does_not_join_two_books_of_one_title() -> None:
    # The reviewer's reproduction: one stored title on a roundup page, rejected by the editor.
    roundup = "https://people.com/what-dua-lipa-is-reading-book-club-7814489"
    history = _two_runs(
        _mention("Home", ["Marilynne Robinson"], roundup, roundup),
        _mention("Home", ["Toni Morrison"], roundup, roundup),
        reject_first=True,
    )

    by_author = {record["primary_authors"][0]: record for record in history}
    assert sorted(by_author) == ["Marilynne Robinson", "Toni Morrison"]
    assert by_author["Marilynne Robinson"]["candidate_id"] != by_author["Toni Morrison"]["candidate_id"]
    assert by_author["Toni Morrison"].get("editor_status", "") != "reject"


def test_a_week_dated_chart_does_not_join_the_two_elon_musk_books() -> None:
    # The #434/#451 pair, one day apart on a chart page that names no title.
    chart = "https://www.amazon.com/charts/2026-08-30/mostread/nonfiction"
    history = _two_runs(
        _mention("Elon Musk", ["Walter Isaacson"], chart, chart),
        _mention("Elon Musk", ["Ashlee Vance"], chart, chart),
    )

    assert _authors_by_record(history) == [["Ashlee Vance"], ["Walter Isaacson"]]


def test_two_readings_with_different_isbns_stay_two_even_on_a_page_naming_the_title() -> None:
    history = _two_runs(
        {**_mention("Home Fires", ["Ann Lee"], BOOK_URL, BOOK_URL), "isbn": "9780000000002"},
        {**_mention("Home Fires", ["Bo Chen"], BOOK_URL, BOOK_URL), "isbn": "9780000000019"},
    )

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


def test_a_one_word_title_never_qualifies_even_when_the_slug_names_it() -> None:
    url = "https://www.bookpage.com/reviews/home-review/"
    history = _two_runs(_mention("Home", ["Ann Lee"], url, url), _mention("Home", ["Bo Chen"], url, url))

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


def test_a_url_that_names_no_title_does_not_join_two_people() -> None:
    url = "https://www.bookpage.com/reviews/12345/"
    history = _two_runs(_mention("Home Fires", ["Ann Lee"], url, url), _mention("Home Fires", ["Bo Chen"], url, url))

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


def test_urls_differing_only_in_the_query_name_no_title_and_join_nothing() -> None:
    history = _two_runs(
        _mention("Home Fires", ["Ann Lee"], "https://books.example.com/book.php?id=1"),
        _mention("Home Fires", ["Bo Chen"], "https://books.example.com/book.php?id=2"),
    )

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


@pytest.mark.parametrize(
    ("url", "title", "names"),
    [
        # The slug drops "in" and the apostrophe of a curly apostrophe.
        (
            "https://www.bookpage.com/reviews/dont-hike-naked-switzerland-review/",
            "Don’t Hike Naked in Switzerland",
            True,
        ),
        ("https://www.bookpage.com/reviews/dont-hike-naked-in-switzerland/", "Don't Hike Naked in Switzerland", True),
        # Diacritics are dropped on both sides; a subtitle is not needed in the slug.
        ("https://example.com/books/cafe-society-review", "Café Society: A History", True),
        ("https://example.com/books/caf%C3%A9-society", "Cafe Society", True),
        # The title's words must be contiguous, apart from stop words, and in order.
        ("https://example.com/books/hike-naked-dont-switzerland", "Don't Hike Naked in Switzerland", False),
        ("https://example.com/books/dont-hike-very-naked-switzerland", "Don't Hike Naked in Switzerland", False),
        # Whole slug words only, in one path segment.
        ("https://example.com/books/homes-fires", "Home Fires", False),
        ("https://example.com/home/fires", "Home Fires", False),
        # Fewer than two significant words never qualify.
        ("https://example.com/reviews/home-review", "Home", False),
        ("https://example.com/reviews/the-road-review", "The Road", False),
        # A query names nothing.
        ("https://example.com/book.php?title=home-fires", "Home Fires", False),
    ],
)
def test_link_names_title(url: str, title: str, names: bool) -> None:
    assert link_names_title(url, title) is names


# ── The link rule is a fallback, and opt-in ───────────────────────────────


A_URL = "https://www.bookpage.com/reviews/home-fires-ann-lee-review/"


def _stored_a() -> dict[str, Any]:
    key = "home fires|ann lee"
    return {
        **_stored(key, "Home Fires", ["Ann Lee"], A_URL, "Stored."),
        "candidate_id": candidate_id_for(key),
        "candidate_category": "fiction",
        "authoritative_work_type": "novel",
        "authoritative_genre": "fiction",
    }


def _a_outcome(rows: list[dict[str, Any]]) -> tuple[Any, ...]:
    """Row A's reconciled fields, whether it ends visible or excluded."""
    aliases = empty_alias_table()
    aliases["aliases"]["home fires|ann lee"] = candidate_id_for("home fires|ann lee")
    candidates, exclusions = build_scouting_candidates(
        rows, "2026-11-21", candidate_history=[_stored_a()], candidate_identity_aliases=aliases, source_list_urls=()
    )
    found = [
        (candidate.data["identity_key"], candidate.data.get("candidate_category"), "visible")
        for candidate in candidates
        if candidate.data["primary_authors"] == ["Ann Lee"]
    ] + [
        (item["identity_key"], item.get("exclusion_reason"), "excluded")
        for item in exclusions
        if item.get("primary_authors") == ["Ann Lee"]
    ]
    (outcome,) = found
    return outcome


def test_a_link_match_never_blocks_another_rows_ordinary_match() -> None:
    a_row = _mention("Home Fires", ["Ann Lee"], A_URL, A_URL)
    b_same_url = _mention("Home Fires", ["Bo Chen"], A_URL, A_URL)
    b_other_url = _mention("Home Fires", ["Bo Chen"], "https://www.bookpage.com/reviews/home-fires-bo-chen-review/")

    # Alone, A takes its stored authoritative genre and is excluded as fiction.
    alone = _a_outcome([a_row])
    assert alone == ("home fires|ann lee", "fiction", "excluded")
    assert _a_outcome([a_row, b_same_url]) == alone
    assert _a_outcome([a_row, b_other_url]) == alone


def _kinsella_and_brand() -> tuple[dict[str, Any], dict[str, Any]]:
    kinsella = _mention("Don’t Hike Naked in Switzerland", ["Patrick Kinsella"], REVIEW_URL, REVIEW_URL)
    stored = {
        **kinsella,
        "identity_key": "don t hike naked in switzerland|patrick kinsella",
        "source_evidence": [{key: kinsella[key] for key in ("source_name", "source_url", "evidence_url")}],
    }
    brand = _mention("Don't Hike Naked in Switzerland", ["Lonely Planet"], REVIEW_URL, REVIEW_URL)
    return stored, brand


def test_resolve_history_match_never_applies_the_link_rule() -> None:
    stored, brand = _kinsella_and_brand()

    assert resolve_history_match(brand, [stored], empty_alias_table()) == (None, None)
    assert resolve_history_match(brand, KeyedHistory.of([stored]), empty_alias_table()) == (None, None)


def test_the_link_rule_is_the_reconciliation_s_explicit_fallback() -> None:
    stored, brand = _kinsella_and_brand()
    keyed = KeyedHistory.of([stored])
    links = PerBookLinks.of([stored, brand])

    assert resolve_linked_history_match(brand, keyed, empty_alias_table(), links) == (
        stored,
        candidate_id_for(stored["identity_key"]),
    )
    # A record another row of the run already matches is not available to it.
    assert resolve_linked_history_match(brand, keyed, empty_alias_table(), links, unavailable={id(stored)}) == (
        None,
        None,
    )


# ── Which author reading is kept ──────────────────────────────────────────


def test_a_title_in_the_slug_never_counts_as_an_author_named_there() -> None:
    url = "https://www.bookpage.com/reviews/steve-jobs-review/"
    history = _two_runs(
        _mention("Steve Jobs", ["Walter Isaacson"], url, url), _mention("Steve Jobs", ["Steve Jobs"], url, url)
    )

    (record,) = history
    assert record["primary_authors"] == ["Walter Isaacson"]


def test_a_short_author_name_inside_the_title_slug_is_not_named_there() -> None:
    url = "https://example.com/reviews/a-li-of-things"
    history = _two_runs(_mention("A Li of Things", ["Ann Lee"], url, url), _mention("A Li of Things", ["Li"], url, url))

    (record,) = history
    assert record["primary_authors"] == ["Ann Lee"]


def test_a_brand_that_starts_the_publisher_name_loses_to_the_person() -> None:
    url = "https://www.bookpage.com/reviews/lonely-planet-italy-review/"
    brand = {
        **_mention("Lonely Planet Italy", ["Lonely Planet"], url, url),
        "publisher": "Lonely Planet Global Limited",
    }
    person = _mention("Lonely Planet Italy", ["Duncan Garwood"], url, url)

    for first, second in ((brand, person), (person, brand)):
        (record,) = _two_runs(first, second)
        assert record["primary_authors"] == ["Duncan Garwood"]


def test_two_people_and_no_name_in_the_slug_keep_the_stored_reading() -> None:
    for first, second in (("Ann Lee", "Bo Chen"), ("Bo Chen", "Ann Lee")):
        (record,) = _two_runs(
            _mention("Home Fires", [first], BOOK_URL.replace("-ann-lee", ""), BOOK_URL.replace("-ann-lee", "")),
            _mention("Home Fires", [second], BOOK_URL.replace("-ann-lee", ""), BOOK_URL.replace("-ann-lee", "")),
        )
        assert record["primary_authors"] == [first]


def test_the_author_the_slug_names_after_the_title_wins_in_either_order() -> None:
    for first, second in (("Ann Lee", "Bo Chen"), ("Bo Chen", "Ann Lee")):
        (record,) = _two_runs(
            _mention("Home Fires", [first], BOOK_URL, BOOK_URL), _mention("Home Fires", [second], BOOK_URL, BOOK_URL)
        )
        assert record["primary_authors"] == ["Ann Lee"]


def test_probable_duplicates_does_not_pair_two_readings_on_a_roundup_page() -> None:
    roundup = "https://people.com/amazon-top-20-books-of-2026-so-far-11994692"
    history = [
        _stored("home|marilynne robinson", "Home", ["Marilynne Robinson"], roundup, ""),
        _stored("home|toni morrison", "Home", ["Toni Morrison"], roundup, ""),
    ]

    report = probable_duplicate_pairs(history, empty_alias_table())

    assert report["pairs"] == []
    assert [item["normalized_title"] for item in report["author_disagreements"]] == ["home"]


# ── Round 2: the stored author stays unless the evidence is positive ──────


NUEVOS_SOURCE = "NuevosLibros — Historia"


def _nuevos(title: str, authors: list[str], url: str, publisher: str = "") -> dict[str, Any]:
    mention = {**_mention(title, authors, url), "source_name": NUEVOS_SOURCE}
    return {**mention, "publisher": publisher} if publisher else mention


def test_a_publisher_named_before_the_title_never_replaces_the_stored_person() -> None:
    # The real record: a NuevosLibros slug is <publisher>-<title>[-<author>].
    url = "https://nuevoslibros.com/libro/espasa-excelencia-espana"
    for publisher in ("", "Espasa"):
        (record,) = _two_runs(
            _nuevos("Excelencia España", ["Tomás Alía"], url),
            _nuevos("Excelencia España", ["Espasa"], url, publisher),
        )
        assert record["primary_authors"] == ["Tomás Alía"], publisher


def test_the_brand_never_wins_over_the_person_whatever_the_slug_says() -> None:
    url = "https://nuevoslibros.com/libro/penguin-home-fires"
    brand = _nuevos("Home Fires", ["Penguin"], url, "Penguin Random House")
    person = _nuevos("Home Fires", ["Ann Lee"], url)
    for first, second in ((brand, person), (person, brand)):
        (record,) = _two_runs(first, second)
        assert record["primary_authors"] == ["Ann Lee"]


def test_without_a_publisher_field_a_name_before_the_title_keeps_the_stored_reading() -> None:
    url = "https://nuevoslibros.com/libro/penguin-home-fires"
    for first, second in (("Penguin", "Ann Lee"), ("Ann Lee", "Penguin")):
        (record,) = _two_runs(_nuevos("Home Fires", [first], url), _nuevos("Home Fires", [second], url))
        assert record["primary_authors"] == [first]


# ── Round 2: a page that names the title is not always one book's page ────


@pytest.mark.parametrize(
    "url",
    [
        "https://www.bookpage.com/topics/elon-musk/",
        "https://www.bookpage.com/authors/elon-musk/",
        "https://www.bookpage.com/Topics/elon-musk-biography/",
    ],
)
def test_a_listing_page_named_like_the_title_does_not_absorb_another_book(url: str) -> None:
    history = _two_runs(
        _mention("Elon Musk", ["Walter Isaacson"], url), _mention("Elon Musk", ["Ashlee Vance"], url), reject_first=True
    )

    by_author = {record["primary_authors"][0]: record for record in history}
    assert sorted(by_author) == ["Ashlee Vance", "Walter Isaacson"]
    assert by_author["Ashlee Vance"].get("editor_status", "") != "reject"


@pytest.mark.parametrize(
    ("url", "title"),
    [
        ("https://example.com/tag/new-york", "New York"),
        ("https://example.com/category/true-crime", "True Crime"),
        ("https://example.com/search/home-fires", "Home Fires"),
        ("https://example.com/genres/true-crime/", "True Crime"),
        ("https://example.com/lists/home-fires-and-more", "Home Fires"),
        ("https://www.bookpage.com/reviews/two-books-called-the-good-life-reviewed", "The Good Life"),
        ("https://people.com/best-books-of-2026-so-far-123", "Best Books"),
    ],
)
def test_a_page_that_names_the_title_but_lists_books_joins_nothing(url: str, title: str) -> None:
    assert not link_names_title(url, title)
    history = _two_runs(_mention(title, ["Ann Lee"], url), _mention(title, ["Bo Chen"], url), reject_first=True)

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


NEW_YORKER = (
    "https://www.newyorker.com/magazine/2026/06/15/"
    "the-lost-soldiers-homebound-once-upon-a-time-there-was-truth-my-world-is-melting"
)


@pytest.mark.parametrize(
    "title", ["The Lost Soldiers", "Homebound", "Once Upon a Time There Was Truth", "My World Is Melting"]
)
def test_no_title_of_a_slug_stringing_several_titles_is_named_as_one_book(title: str) -> None:
    # "Homebound" is one word, so it never names one book; the other three fail the caps.
    assert not link_names_title(NEW_YORKER, title)


@pytest.mark.parametrize(
    ("url", "title", "authors"),
    [
        # Real per-book slugs from Candidate History, with the record's authors:
        # a publisher before the title, the author, an ISBN, an ID or one more
        # word after it, page words.
        (REVIEW_URL, "Don’t Hike Naked in Switzerland", ["Patrick Kinsella"]),
        ("https://nuevoslibros.com/libro/fondo-de-cultura-economica-historia-del-diablo", "Historia del diablo.", []),
        ("https://nuevoslibros.com/libro/alfaguara-textos-recobrados-1919-1929", "Textos recobrados: 1919-1929", []),
        (
            "https://nuevoslibros.com/libro/la-felguera-matar-a-la-bestia-historia-secreta-de-la-guerra-civil-varios-autores",
            "Matar a la bestia. Historia secreta de la Guerra Civil",
            ["VV. AA."],
        ),
        ("https://todostuslibros.com/libros/curso-de-filosofia_978-84-254-5336-6", "Curso de Filosofía", []),
        (
            "https://people.com/bestselling-maid-author-stephanie-land-reveals-the-privilege-to-feel-see-the-cover-exclusive-12187894",
            "The Privilege to Feel",
            ["Stephanie Land"],
        ),
        ("https://people.com/reality-tv-is-the-devil-cover-reveal-exclusive-12012384", "Reality TV Is the Devil", []),
        ("https://beacon.org/Big-Labors-Big-Shift-P2621.aspx", "Big Labor's Big Shift", []),
        (
            "https://perlentaucher.de/buch/katrin-wilkens/komm-du-mal-in-mein-alter.html",
            "Komm du mal in mein Alter",
            [],
        ),
        (
            "https://thebailliegiffordprize.co.uk/books-and-authors/stay-alive-by-ian-buruma",
            "Stay Alive",
            ["Ian Buruma"],
        ),
        (
            "https://bookpage.com/reviews/receipts-from-the-bookshop-kate-clapham-book-review",
            "Receipts From the Bookshop",
            ["Katie Clapham"],
        ),
        ("https://bookpage.com/interviews/caroline-paul-interview-why-fly", "Why Fly", ["Caroline Paul"]),
        # A book's page deeper under a listing segment is still one book's page.
        (
            "https://panmacmillan.com/authors/alexander-lee/the-first-ghetto/9781529066500",
            "The First Ghetto: Venice and the Jews",
            [],
        ),
    ],
)
def test_real_per_book_slugs_still_name_their_title(url: str, title: str, authors: list[str]) -> None:
    assert link_names_title(url, title, authors)


@pytest.mark.parametrize(
    ("url", "title"),
    [
        (
            "https://audiobooks.com/audiobook/atomic-habits-an-easy-and-proven-way-to-build-good-habits-and-break-bad-ones/343304",
            "Atomic Habits",
        ),
        (
            "https://nonfiction.fr/article-12824-justice-sociale-pourquoi-la-partie-nest-pas-finie.htm",
            "Justice sociale",
        ),
    ],
)
def test_a_real_page_whose_slug_spells_the_full_subtitle_is_not_taken_as_one_book_s(url: str, title: str) -> None:
    # The price of the cap: the address alone cannot tell a stored title's
    # missing subtitle from the other books of a roundup.
    assert not link_names_title(url, title)


def test_only_the_evidence_url_is_a_per_book_link() -> None:
    # Two rows on two pages share a source URL whose slug names the title.
    shared = "https://www.bookpage.com/reviews/home-fires-review/"
    history = _two_runs(
        _mention("Home Fires", ["Ann Lee"], "https://www.bookpage.com/r/1", shared),
        _mention("Home Fires", ["Bo Chen"], "https://www.bookpage.com/r/2", shared),
    )

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


# ── Round 2: a URL that cannot be parsed is not a link ────────────────────


BAD_URL = "https://[bad/home-fires"


def test_a_malformed_evidence_url_never_stops_the_reconciliation() -> None:
    history = _two_runs(_mention("Home Fires", ["Ann Lee"], BAD_URL), _mention("Home Fires", ["Bo Chen"], BAD_URL))

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


def test_a_malformed_evidence_url_never_stops_probable_duplicates() -> None:
    history = [
        _stored("home fires|ann lee", "Home Fires", ["Ann Lee"], BAD_URL, ""),
        _stored("home fires|bo chen", "Home Fires", ["Bo Chen"], BAD_URL, ""),
    ]

    report = probable_duplicate_pairs(history, empty_alias_table())

    assert report["pairs"] == []
    assert [item["normalized_title"] for item in report["author_disagreements"]] == ["home fires"]


# ── Round 3: the caps hold whatever names the slug spells ─────────────────


@pytest.mark.parametrize(
    ("url", "title", "publisher"),
    [
        (NEW_YORKER, "The Lost Soldiers", ""),
        ("https://example.com/the-good-life-and-other-new-memoirs", "The Good Life", ""),
        ("https://example.com/the-good-life-two-books-one-title", "The Good Life", ""),
        ("https://example.com/home-fires-and-nine-more-books-to-read", "Home Fires", ""),
        ("https://example.com/elon-musk-biography-roundup", "Elon Musk", ""),
        ("https://example.com/people/elon-musk", "Elon Musk", ""),
        ("https://example.com/subjects/elon-musk/", "Elon Musk", ""),
        ("https://example.com/collection/elon-musk/", "Elon Musk", ""),
        ("https://example.com/topics/books/elon-musk/", "Elon Musk", ""),
        (
            "https://example.com/penguin-books-best-home-fires-and-nine-more-of-the-year-so-far",
            "Home Fires",
            "Penguin Books",
        ),
    ],
)
def test_a_roundup_or_listing_address_joins_no_two_books(url: str, title: str, publisher: str) -> None:
    assert not link_names_title(url, title, ["Ann Lee"], publisher)
    history = _two_runs(
        {**_mention(title, ["Ann Lee"], url), "publisher": publisher},
        {**_mention(title, ["Bo Chen"], url), "publisher": publisher},
        reject_first=True,
    )

    assert _authors_by_record(history) == [["Ann Lee"], ["Bo Chen"]]


def test_words_spelling_either_reading_s_author_do_not_count_toward_the_cap() -> None:
    # The real BookPage page: the brand reading qualifies because the person
    # it is compared with is the author the slug spells after the title.
    stored, brand = _kinsella_and_brand()

    assert not link_names_title(REVIEW_URL, "Don't Hike Naked in Switzerland", ["Lonely Planet"])
    assert PerBookLinks.of([stored, brand]).shared(stored, brand)


KINSELLA_URL = "https://www.bookpage.com/reviews/home-fires-patrick-kinsella-review/"


@pytest.mark.parametrize(
    ("person", "publisher"),
    [("Patrick Kinsella", "Patrick Kinsella Books"), ("John Murray", "John Murray Press")],
)
def test_a_person_the_slug_names_after_the_title_is_not_the_brand(person: str, publisher: str) -> None:
    url = KINSELLA_URL.replace("patrick-kinsella", "-".join(person.casefold().split()))
    named = {**_mention("Home Fires", [person], url, url), "publisher": publisher}
    other = _mention("Home Fires", ["Jane Roe"], url, url)
    for first, second in ((named, other), (other, named)):
        (record,) = _two_runs(first, second)
        assert record["primary_authors"] == [person]


ANN_BO_URL = "https://www.bookpage.com/reviews/home-fires-ann-lee-bo-chen-review/"


def test_co_authors_read_on_different_days_are_both_kept_in_slug_order() -> None:
    for first, second in (("Ann Lee", "Bo Chen"), ("Bo Chen", "Ann Lee")):
        (record,) = _two_runs(
            _mention("Home Fires", [first], ANN_BO_URL, ANN_BO_URL),
            _mention("Home Fires", [second], ANN_BO_URL, ANN_BO_URL),
        )
        assert record["primary_authors"] == ["Ann Lee", "Bo Chen"]
        # Both readings are kept, so no other reading is noted.
        assert "Другое прочтение" not in _bookpage_note(record)


def test_a_later_full_reading_leaves_the_joined_co_authors_unchanged() -> None:
    aliases = empty_alias_table()
    history: list[dict[str, Any]] = []
    for day, authors in (
        ("2026-11-20", ["Ann Lee"]),
        ("2026-11-21", ["Bo Chen"]),
        ("2026-11-22", ["Ann Lee", "Bo Chen"]),
    ):
        history = _run([_mention("Home Fires", authors, ANN_BO_URL, ANN_BO_URL)], day, history, aliases, frozenset())

    (record,) = history
    assert record["primary_authors"] == ["Ann Lee", "Bo Chen"]
    assert record["last_seen_date"] == "2026-11-22"

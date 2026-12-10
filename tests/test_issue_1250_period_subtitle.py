"""Regression coverage for issue #1250: a subtitle after a period.

Book 3350 of the 2026-11-27 run, «Autodafés. Ces livres qu'on brûle» by Leo
Löwenthal, was refused by its Eyrolles product page, which names the book
``Autodafés``.  The work key cuts a subtitle only at a colon, so the period
title kept its subtitle and a one-word page title never matched it.  The
same page prints its ISBN only on its ``workExample`` edition, which was not
read.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from autoscout.grounded_description import BoundedHTTPFetcher
from autoscout.grounded_description import DiscoveryResult
from autoscout.grounded_description import DurableTarget
from autoscout.grounded_description import FetchedSource
from autoscout.grounded_description import HTTPResponse
from autoscout.grounded_description import _identity_reason
from autoscout.grounded_description import _period_main_title
from autoscout.grounded_description import _structured_book_isbn
from autoscout.identity import normalize_work_title

FIXTURE = Path(__file__).parent / "fixtures" / "issue-1250-eyrolles-product-page" / "autodafes.html"
EYROLLES_URL = "https://www.eyrolles.com/Loisirs/Livre/autodafes-9782728809141/"
TARGET_TITLE = "Autodafés. Ces livres qu’on brûle"
AUTHOR = "Leo Löwenthal"


def _target(title: str = TARGET_TITLE, *authors: str) -> DurableTarget:
    authors = authors or (AUTHOR,)
    return DurableTarget(
        candidate_id="issue-1250-target",
        title=title,
        primary_authors=authors,
        record={"title": title, "primary_authors": list(authors)},
    )


def _source(title: str, *, authors: tuple[str, ...] = (AUTHOR,)) -> FetchedSource:
    return FetchedSource(
        url=EYROLLES_URL,
        source_kind="retailer",
        source_family="retailer",
        owner_id="eyrolles",
        source_language="fr",
        title=title,
        primary_authors=authors,
        subject_text="Conférence tenue à Berlin en 1983 pour la commémoration du grand autodafé nazi de mai 1933.",
        checked_date="2026-11-27",
    )


class _FixtureTransport:
    def request(self, url: str, **_kwargs: object) -> HTTPResponse:
        return HTTPResponse(
            url=url,
            status=200,
            headers={"content-type": "text/html; charset=utf-8"},
            body=FIXTURE.read_bytes(),
        )


def _fetch_eyrolles() -> FetchedSource:
    discovery = DiscoveryResult(
        url=EYROLLES_URL,
        source_kind="retailer",
        source_family="retailer",
        owner_id="eyrolles",
        source_language="fr",
        classification="classified",
    )
    return BoundedHTTPFetcher(transport=_FixtureTransport()).fetch(discovery, checked_date="2026-11-27")


def test_the_eyrolles_page_matches_the_period_subtitle_title() -> None:
    page = _fetch_eyrolles()

    assert page.title == "Autodafés"
    assert _identity_reason(_target(), page) == ""


def test_a_one_word_main_title_matches_the_period_subtitle_title() -> None:
    assert _identity_reason(_target(), _source("Autodafés")) == ""


def test_a_colon_subtitle_matches_a_period_subtitle() -> None:
    assert _identity_reason(_target(), _source("Autodafés : ces livres qu'on brûle")) == ""
    assert _identity_reason(_target("Autodafés : ces livres qu'on brûle"), _source(TARGET_TITLE)) == ""


def test_the_period_main_title_matches_only_exactly() -> None:
    assert _identity_reason(_target("Salt. A Story", "Kari Nordmann"), _source("The Salt Path")) == "title_mismatch"
    assert _identity_reason(_target("Salt", "Kari Nordmann"), _source("The Salt Path. A Memoir")) == "title_mismatch"


def test_two_period_titles_with_different_subtitles_do_not_match() -> None:
    target = _target("Letters. Volume One", "Kari Nordmann")
    assert _identity_reason(target, _source("Letters. Volume Two", authors=("Kari Nordmann",))) == "title_mismatch"


def test_a_different_author_still_fails_identity() -> None:
    assert _identity_reason(_target(), _source("Autodafés", authors=("Kari Nordmann",))) == "author_mismatch"


@pytest.mark.parametrize(
    "title",
    [
        "J. R. R. Tolkien and the Ring",
        "Dr. Jekyll and Mr. Hyde",
        "St. Petersburg Nights",
        "Mrs. Dalloway",
        "Collected Letters vol. 2",
        "Collected Letters, Vol. Two",
        "Wait... What Comes Next",
        "No Subtitle Here",
        "Sta. Teresa de Jesús",
        "Gral. San Martín",
        "Hrsg. von Anna Weber",
    ],
)
def test_a_period_that_is_not_a_subtitle_break_gives_no_main_title(title: str) -> None:
    assert _period_main_title(title, ()) == ""


def test_an_author_name_before_the_period_is_no_main_title() -> None:
    assert _period_main_title("Leo Löwenthal. Autodafés", (AUTHOR,)) == ""


def test_a_real_period_subtitle_gives_its_main_title() -> None:
    assert _period_main_title(TARGET_TITLE, (AUTHOR,)) == "Autodafés"
    assert _period_main_title("1984. A Novel", ()) == "1984"


def test_the_identity_key_keeps_the_period_subtitle() -> None:
    assert normalize_work_title(TARGET_TITLE) == "autodafés ces livres qu on brûle"


def test_the_eyrolles_page_yields_its_work_example_isbn() -> None:
    assert _fetch_eyrolles().isbn == "9782728809141"


def test_disagreeing_work_example_isbns_yield_no_isbn() -> None:
    record = {
        "@type": "Book",
        "name": "Autodafés",
        "workExample": [
            {"@type": "Book", "isbn": "9782728809141"},
            {"@type": "Book", "isbn": "9780593655047"},
        ],
    }

    assert _structured_book_isbn(record) == ""


def test_a_records_own_isbn_wins_over_its_work_examples() -> None:
    record = {
        "@type": "Book",
        "name": "The Anxious Generation",
        "isbn": "9780593655030",
        "workExample": [{"@type": "Book", "isbn": "9780593655047"}],
    }

    assert _structured_book_isbn(record) == "9780593655030"

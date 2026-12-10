"""Regression coverage for issue #1251: a Nonfiction.fr review's book card.

Book 3350 of the 2026-11-27 run, «Autodafés. Ces livres qu'on brûle» by Leo
Löwenthal, was refused by its own Nonfiction.fr evidence page as
``title_mismatch``. The page is headed by the review's headline, «Brûler des
livres, puis des hommes», and names the book only in its book card, which the
grounded fetcher did not read. The fetcher now reads that card with the
collector's own parser.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from autoscout.grounded_description import BoundedHTTPFetcher
from autoscout.grounded_description import DiscoveryResult
from autoscout.grounded_description import FetchedSource
from autoscout.grounded_description import GroundedDescriptionStage
from autoscout.grounded_description import HTTPResponse
from autoscout.grounded_description import SynthesisResult
from autoscout.grounded_description import committed_source_classifier

FIXTURES = Path(__file__).parent / "fixtures"
PAGE = FIXTURES / "issue-1251-nonfiction-fr-review-page" / "bruler-des-livres.html"
JOINT_CARD_PAGES = FIXTURES / "nonfiction-fr" / "review-pages-joint-two-books.json"
REVIEW_URL = "https://www.nonfiction.fr/article-12935-bruler-des-livres-puis-des-hommes.htm"
HEADLINE = "Brûler des livres, puis des hommes"
TITLE = "Autodafés. Ces livres qu’on brûle"
AUTHOR = "Leo Löwenthal"
DESCRIPTION = (
    "Лекция Лео Лёвенталя, прочитанная в Берлине в 1983 году к годовщине нацистского сожжения книг. "
    "Автор, последний представитель Франкфуртской школы, разбирает этот феномен с трёх сторон: "
    "стирание истории, преследование неугодных и уничтожение самого субъекта."
)


class _PageTransport:
    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.urls: list[str] = []

    def request(self, url: str, **_: Any) -> HTTPResponse:
        self.urls.append(url)
        return HTTPResponse(url, 200, {"content-type": "text/html; charset=utf-8"}, self.pages[url].encode("utf-8"))


class _NoDiscovery:
    def __init__(self) -> None:
        self.classifier = committed_source_classifier()

    def discover(self, _: Any, **__: Any) -> list[DiscoveryResult]:
        return []


class _Synthesizer:
    def synthesize(self, *_: Any, **__: Any) -> SynthesisResult:
        return SynthesisResult(DESCRIPTION)


def _page_html() -> str:
    return PAGE.read_text(encoding="utf-8")


def _joint_card() -> str:
    pages = json.loads(JOINT_CARD_PAGES.read_text(encoding="utf-8"))["pages"]
    (page,) = pages.values()
    return str(page["html"])


def _with_card(card: str) -> str:
    html = _page_html()
    start = html.index('<aside class="post-content__book')
    end = html.index("</aside>", start) + len("</aside>")
    return html[:start] + card + html[end:]


def _fetch(html: str, *, url: str = REVIEW_URL, origin: str = "row_evidence") -> FetchedSource:
    classification = committed_source_classifier().classify(url)
    result = DiscoveryResult.from_mapping({**classification, "url": url, "origin": origin, "source_language": "fr"})
    fetcher = BoundedHTTPFetcher(transport=_PageTransport({url: html}), min_host_interval_seconds=0)
    return fetcher.fetch(result, checked_date="2026-11-27")


def _candidate(title: str = TITLE, authors: tuple[str, ...] = (AUTHOR,)) -> dict[str, Any]:
    evidence = {
        "evidence_url": REVIEW_URL,
        "source_url": "https://www.nonfiction.fr/",
        "source_name": "Nonfiction.fr",
        "source_family": "media/curated list",
        "signal_family": "media/curated list",
        "language": "fr",
        "market": "France",
    }
    return {
        "candidate_id": "candidate-issue-1251",
        "identity_key": f"{title.casefold()}|{authors[0].casefold()}",
        "title": title,
        "primary_authors": list(authors),
        "publisher": "Rue d'Ulm",
        "candidate_category": "adult nonfiction",
        "update_delta": "new",
        "primary_signal": dict(evidence),
        "source_evidence": [evidence],
    }


def _run(candidate: dict[str, Any], html: str) -> Any:
    transport = _PageTransport({REVIEW_URL: html})
    stage = GroundedDescriptionStage(
        _NoDiscovery(),
        BoundedHTTPFetcher(transport=transport, min_host_interval_seconds=0),
        _Synthesizer(),
        max_workers=1,
    )
    artifact = stage.run(
        [candidate], operation_id="issue-1251", operation_date="2026-11-27", force_candidates=True, history=[]
    )
    assert transport.urls == [REVIEW_URL]
    return artifact.outcomes[0]


@pytest.mark.parametrize("origin", ["row_evidence", "discovery"])
def test_the_review_page_is_read_by_its_book_card(origin: str) -> None:
    source = _fetch(_page_html(), origin=origin)

    assert source.title == TITLE
    assert source.primary_authors == (AUTHOR,)
    assert source.states_book_author
    # The headline is kept as the page heading, and the review body stays the subject.
    assert source.heading_title == HEADLINE
    assert "Rue d’Ulm publient la conférence" in source.subject_text


def test_the_review_page_grounds_the_book_its_card_names() -> None:
    outcome = _run(_candidate(), _page_html())

    assert outcome.outcome == "single_source", outcome.reason_code
    assert [(source.canonical_url, source.origin) for source in outcome.research_sources] == [
        (REVIEW_URL, "row_evidence")
    ]


def test_the_review_page_does_not_ground_another_book_by_the_same_author() -> None:
    outcome = _run(_candidate("Ce que lire veut dire"), _page_html())

    assert (outcome.outcome, outcome.reason_code) == ("attempted_no_description", "title_mismatch")


def test_a_joint_review_card_lends_no_book_to_the_page() -> None:
    source = _fetch(_with_card(_joint_card()))

    assert source.title == HEADLINE
    assert source.primary_authors == ()
    assert source.heading_title == ""


@pytest.mark.parametrize("title", ["Une préhistoire des femmes", "Aux origines de la domination masculine"])
def test_a_joint_review_card_grounds_neither_of_its_books(title: str) -> None:
    author = "Anne Augereau" if title.startswith("Une") else "Claudine Cohen"
    outcome = _run(_candidate(title, (author,)), _with_card(_joint_card()))

    assert (outcome.outcome, outcome.reason_code) == ("attempted_no_description", "title_mismatch")


def test_an_incomplete_card_keeps_the_ordinary_reading() -> None:
    card = _page_html()
    card = card.replace('<p class="ma0 f-pn">Rue d\'Ulm</p>', "")
    source = _fetch(card)

    assert source.title == HEADLINE
    assert source.primary_authors == ()


@pytest.mark.parametrize(
    "url",
    ["https://www.example.org/article-12935.htm", "https://www.nonfiction.fr.example.org/article-12935.htm"],
)
def test_the_same_card_on_another_host_keeps_the_ordinary_reading(url: str) -> None:
    source = _fetch(_page_html(), url=url, origin="discovery")

    assert source.title == HEADLINE
    assert source.primary_authors == ()
    assert source.heading_title == ""


def test_a_schema_org_book_name_still_takes_precedence_over_the_card() -> None:
    record = json.dumps(
        {
            "@context": "https://schema.org",
            "@type": "Book",
            "name": "Autodafés",
            "author": {"@type": "Person", "name": AUTHOR},
        },
        ensure_ascii=False,
    )
    html = _page_html().replace("</head>", f'<script type="application/ld+json">{record}</script></head>', 1)
    assert "application/ld+json" in html

    source = _fetch(html)

    assert source.title == "Autodafés"

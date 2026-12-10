"""The page-category matching keeps short results only, so a page's long texts leave nothing behind (#1341)."""

from __future__ import annotations

import gc
import tracemalloc
from typing import Any

from autoscout import page_category_allowlist
from autoscout.page_category_allowlist import _names_author_tuple
from autoscout.page_category_allowlist import _person_forms
from autoscout.page_category_allowlist import _person_names
from autoscout.page_category_allowlist import _states_nothing
from autoscout.page_category_allowlist import _title_forms
from autoscout.page_category_allowlist import filter_mentions
from autoscout.page_category_allowlist import page_categories
from tests.object_graph_support import size_of_graph

URL = "https://www.bookcritics.org/awards/"
WORDS = "the quiet river carried letters from a distant country into every house along the valley".split()


def _annotation(number: int, words: int = 150) -> str:
    return f"Note {number}: " + " ".join(WORDS[(number + index) % len(WORDS)] for index in range(words))


def _row(number: int) -> str:
    return (
        f"<li><h4>Author Number{number}</h4><div><em>Title {number}</em> <span>Press</span>"
        f"<p>{_annotation(number)}</p></div></li>"
    )


# The matching compares every book with every row, so the page is kept short.
# Three rows hold about 11 kB after the page when only short calls are kept,
# and about 470 kB when every call is: the limit is far from both.
ROWS = 3
PAGE = (
    '<ul><li><h3>Nonfiction</h3><ul class="finalists-list">'
    + "".join(_row(number) for number in range(ROWS))
    + "</ul></li></ul>"
)
SOURCE = {"name": "Prize", "family": "award", "url": URL, "language": "en", "page_category_allowlist": ["Nonfiction"]}


def _book(number: int) -> dict[str, Any]:
    return {
        "title": f"Title {number}",
        "primary_authors": [f"Author Number{number}"],
        "source_url": URL,
        "evidence_url": URL,
        "signal_type": "award",
        "candidate_category": "Nonfiction",
    }


def _clear_caches() -> None:
    for cache in page_category_allowlist._CACHES:
        cache.cache_clear()
    page_category_allowlist._page_categories.cache_clear()


def test_a_page_of_long_annotations_leaves_the_caches_small() -> None:
    books = [_book(number) for number in range(ROWS)]
    _clear_caches()
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        kept, dropped = filter_mentions(books, PAGE, SOURCE)
        assert len(kept) == ROWS
        del kept, dropped
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()
        _clear_caches()

    # Kept whole, the long annotations' name forms come to more than 400 kB.
    assert retained < 100_000, f"{retained} bytes stayed in memory after the page"


def test_the_kept_and_the_computed_results_are_the_same() -> None:
    long_text = _annotation(1)
    short_text = "Gabriel García Márquez, translated by Edith Grossman"
    assert len(long_text) > page_category_allowlist._CACHED_LENGTH
    _clear_caches()

    for text in (long_text, short_text, short_text):
        assert _person_forms(text) == _person_forms.__wrapped__(text)  # type: ignore[attr-defined]
        assert _person_names(text) == _person_names.__wrapped__(text)  # type: ignore[attr-defined]
        assert _states_nothing(text) == _states_nothing.__wrapped__(text)  # type: ignore[attr-defined]
        assert _title_forms(text) == _title_forms.__wrapped__(text)  # type: ignore[attr-defined]
        authors = ("Gabriel García Márquez",)
        assert _names_author_tuple(text, authors) == _names_author_tuple.__wrapped__(text, authors)  # type: ignore[attr-defined]

    # The short calls were kept.
    assert all(cache.cache_info().hits for cache in page_category_allowlist._CACHES)
    _clear_caches()


def test_a_long_title_text_leaves_no_title_forms_behind() -> None:
    _clear_caches()
    cache = next(cache for cache in page_category_allowlist._CACHES if cache.__wrapped__.__name__ == "_title_forms")

    _title_forms(_annotation(1))
    assert cache.cache_info().currsize == 0
    _title_forms("Title 1")
    assert cache.cache_info().currsize == 1
    _clear_caches()


def test_the_page_cache_keeps_the_last_eight_pages_and_nothing_beyond_their_rows() -> None:
    pages = [PAGE.replace("<span>Press</span>", f"<span>Press {number}</span>") for number in range(9)]
    books = [_book(number) for number in range(8)]
    _clear_caches()
    gc.collect()
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for page in pages:
            kept, dropped = filter_mentions(books, page, SOURCE)
            assert page_categories(page, SOURCE) is page_categories(page, SOURCE)
        del kept, dropped, page
        # What the short helpers keep is bounded on its own; only the pages stay.
        for cache in page_category_allowlist._CACHES:
            cache.cache_clear()
        gc.collect()
        retained = tracemalloc.get_traced_memory()[0] - before
    finally:
        tracemalloc.stop()

    info = page_category_allowlist._page_categories.cache_info()
    assert info.currsize == page_category_allowlist._PAGE_CACHE_SIZE == 8
    # The page and its rows, about three times the page here; ten times would
    # mean the rows kept something the page does not hold.
    bound = page_category_allowlist._PAGE_CACHE_SIZE * 10 * len(pages[0])
    assert retained < bound, f"{retained} bytes stayed for eight pages of {len(pages[0])} characters"
    # The first page is no longer kept: reading it again parses it.
    page_categories(pages[0], SOURCE)
    assert page_category_allowlist._page_categories.cache_info().misses == info.misses + 1
    _clear_caches()


def _nested_page(number: int, rows: int = 1) -> str:
    """Rows nested as deep as a page may go, a word in each element: a word counts once per element around it."""
    depth = page_category_allowlist.MAX_DEPTH - 5
    row = "<li>" + "".join(f"<span>w{number}x{level} " for level in range(depth)) + "</span>" * depth + "</li>"
    return "<h2>Nonfiction</h2><ul>" + row * rows + "</ul>"


def test_the_page_cache_keeps_what_its_pages_hold_within_its_budget(monkeypatch: Any) -> None:
    cache = page_category_allowlist._page_categories
    source = {**SOURCE, "page_category_allowlist": ["Nonfiction"]}
    pages = [_nested_page(number) for number in range(4)]
    _clear_caches()
    page_categories(pages[0], source)
    one_page = size_of_graph(cache)
    # The page keeps some fifty times its characters, so eight such pages at
    # the capture limit would keep gigabytes; the cache is held to its budget.
    assert one_page > 40 * len(pages[0])
    cache.cache_clear()
    monkeypatch.setattr(cache, "budget", int(2.5 * one_page))

    for page in pages:
        page_categories(page, source)

    assert size_of_graph(cache) <= cache.budget
    assert cache.cache_info().currsize == 2
    # The most recent pages are still read once.
    misses = cache.cache_info().misses
    page_categories(pages[-1], source)
    page_categories(pages[-2], source)
    assert cache.cache_info().misses == misses
    # A page heavier than the whole budget is read and not kept.
    monkeypatch.setattr(cache, "budget", one_page // 2)
    cache.cache_clear()
    assert page_categories(pages[0], source) == page_categories(pages[0], source)
    assert cache.cache_info().currsize == 0
    _clear_caches()


def test_a_short_text_with_a_long_result_leaves_no_result_behind() -> None:
    # 512 characters of two-letter words: one rearrangement per split point,
    # some 170 distinct ones, kept per text would be about 90 KB each.
    words = " ".join(first + second for first in "abcdefghijklmnopqrstuvwxyz" for second in "abcdefghij")
    text = words[: page_category_allowlist._CACHED_LENGTH]
    _clear_caches()
    cache = next(cache for cache in page_category_allowlist._CACHES if cache.__wrapped__.__name__ == "_person_forms")

    forms = _person_forms(text)

    assert forms == _person_forms.__wrapped__(text)  # type: ignore[attr-defined]
    assert len(forms) > 150
    assert size_of_graph(cache) < 16_000
    assert _person_forms("Gabriel García Márquez") == _person_forms("Gabriel García Márquez")
    assert cache.cache_info().hits == 1
    _clear_caches()


def test_a_short_text_with_a_long_result_is_computed_once_a_call(monkeypatch: Any) -> None:
    # 94 characters of two-letter words: more forms than a result kept may hold.
    text = " ".join(first + second for first in "abcdefghijklmnopqrstuvwxyz" for second in "abcdefghij")[:94]
    forms = page_category_allowlist.person_forms
    computed: list[str] = []
    monkeypatch.setattr(
        page_category_allowlist, "person_forms", lambda person: computed.append(person) or forms(person)
    )
    # The names of a text are the forms of the whole text and of each person in it, here the same one.
    for helper, calls in ((_person_forms, 1), (_person_names, 2)):
        _clear_caches()
        for _ in range(3):
            computed.clear()
            result = helper(text)
            assert computed == [text] * calls, f"{helper.__name__} computed {len(computed)} times"
            assert result == helper.__wrapped__(text)  # type: ignore[attr-defined]
    _clear_caches()

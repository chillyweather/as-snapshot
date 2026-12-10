"""A page cache keeps what its pages hold within its budget in bytes, whatever a page holds (#1341)."""

from __future__ import annotations

import sys

import pytest

from autoscout import amazon_list_page
from autoscout import page_category_allowlist
from autoscout import source_page_identity
from autoscout.kept_within import kept_within
from autoscout.kept_within import size_of
from autoscout.source_collectors import base
from autoscout.source_page_identity import audible_de_entry_author_names
from tests.object_graph_support import size_of_graph

MIB = 2**20


def test_entries_are_kept_within_the_budget_least_recent_out_first() -> None:
    calls: list[int] = []

    @kept_within(budget=3 * size_of(((("x" * 1000,), ()), "x" * 1000)), maxsize=8)
    def echo(text: str) -> str:
        calls.append(len(text))
        return text[:]

    pages = [chr(ord("a") + number) * 1000 for number in range(5)]
    for page in pages:
        assert echo(page) == page
    # Three pages fit: the last three are kept, the first two are not.
    assert echo.cache_info().currsize == 3
    assert echo.cache_info().kept_bytes <= echo.budget
    echo(pages[-1])
    assert len(calls) == 5
    echo(pages[0])
    assert len(calls) == 6
    # A result heavier than the whole budget is returned and not kept.
    heavy = "z" * 10_000
    assert echo(heavy) == heavy
    assert echo(heavy) == heavy
    assert calls[-2:] == [10_000, 10_000]
    echo.cache_clear()
    assert echo.cache_info().currsize == echo.cache_info().kept_bytes == 0


@pytest.mark.parametrize(
    "cache",
    [
        page_category_allowlist._page_categories,
        amazon_list_page._parsed_page,
        base._page_links,
        source_page_identity._recent_ranking_rows,
    ],
    ids=lambda cache: cache.__wrapped__.__name__,
)
def test_each_page_cache_keeps_eight_pages_within_sixteen_mebibytes(cache: object) -> None:
    info = cache.cache_info()  # type: ignore[attr-defined]
    assert (info.maxsize, info.budget) == (8, 16 * MIB)


def test_a_page_of_short_links_is_kept_within_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each short link is kept twice, as written and resolved: a page of them
    # keeps more than ten times its characters.
    pages = ["".join(f'<a href="{page}-{number:x}">' for number in range(400)) for page in range(4)]
    source_page = "https://www.example.org/lists/bestsellers/fiction/this-week"
    base._page_links.cache_clear()
    assert base.page_links(pages[0], source_page) == base.page_links(pages[0], source_page)
    one_page = base._page_links.cache_info().kept_bytes
    assert one_page > 10 * len(pages[0])
    base._page_links.cache_clear()
    monkeypatch.setattr(base._page_links, "budget", int(2.5 * one_page))

    for page in pages:
        base.page_links(page, source_page)

    assert base._page_links.cache_info().currsize == 2
    assert size_of(base._page_links) <= base._page_links.budget + 64 * 1024
    base._page_links.cache_clear()


class _Entry:
    def __init__(self, fields: dict[str, int]) -> None:
        for name, value in fields.items():
            setattr(self, name, value)


def test_the_keys_of_a_dictionary_are_weighed_as_well_as_its_values() -> None:
    long_key = "k" * 2**21
    # The collector reports only the values of a dictionary whose keys are
    # all strings; an object's own attributes of a name no other has, too.
    many_names = _Entry({f"name {number}": number for number in range(64)} | {long_key: 0})
    page = "".join(f'<a href="/pd/Book-{number}/B0{number:08d}">Von: Autor {number}</a>' for number in range(200))
    paths = audible_de_entry_author_names(page)
    capture = source_page_identity.recent_capture(page, "https://www.audible.de/charts")
    assert capture.audible_de_author_names() == paths

    for root in ({long_key: 1}, [{"a": {long_key: None}}], many_names):
        assert size_of(root) > 2**21
        assert size_of_graph(root) > 2**21
    # The keys of the rows' paths are most of what the page's author names keep.
    for root in (paths, capture):
        assert size_of(root) == size_of_graph(root) > sum(map(sys.getsizeof, paths))
    source_page_identity._RECENT_CAPTURES.clear()

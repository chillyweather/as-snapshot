"""A ranking row field ends with its own element (Issue #1274)."""

from __future__ import annotations

from typing import Any

import pytest

from autoscout.source_page_identity import RankingRow
from autoscout.source_page_identity import ranking_rows

SOURCE: dict[str, Any] = {
    "url": "https://books.example/ranking/",
    "ranking_row_selector": ".row",
    "ranking_rank_selector": ".rank",
    "ranking_title_selector": ".title",
    "ranking_author_selector": ".author",
    "ranking_identifier_selector": ".isbn",
}
DETAIL_SOURCE: dict[str, Any] = {
    **SOURCE,
    "ranking_evidence_url": "detail_page",
    "ranking_detail_link_selector": ".link",
    "ranking_detail_url_pattern": r"https://books\.example/book/[0-9]+",
    "ranking_detail_scope_selector": ".detail",
    "ranking_detail_fields": ["isbn"],
    "ranking_detail_identifier_selector": ".detail-isbn",
    "ranking_detail_identifier_pattern": "(?P<identifier>97[89][0-9]{10})",
    "ranking_detail_max_pages": 5,
}
ISBN = "9780306406157"


def _rows(html: str, **source: Any) -> list[RankingRow]:
    return ranking_rows(html, {**SOURCE, **source})


@pytest.mark.parametrize(
    ("field", "markup", "expected"),
    [
        ("author", '<p class="author"><b>A</b> and <b>B</b> tr.</p>', "A and B tr."),
        ("author", '<span class="author"><a>A</a>, <a>B</a> by/<a>C</a> tr.</span>', "A , B by/ C tr."),
        ("author", '<p class="author"><span><span>A</span> B</span> C</p>', "A B C"),
        ("rank", '<div class="rank"><img src="crown.png"><span>1</span></div>', "1"),
        ("rank", '<div class="rank"><img src="crown.png" /><span>1</span></div>', "1"),
        ("title", '<p class="title">One<br>Two<br/>Three</p>', "One Two Three"),
        ("author", '<p class="author"><img><b>A</b><br>B</p>', "A B"),
        ("title", '<p class="title">One</br>Two</p>', "One Two"),
        ("title", '<p class="title">One</em> Two</p>', "One Two"),
        ("author", '<p class="author"><b>A</b><span style="display:none">X</span> B</p>', "A B"),
        ("author", '<p class="author"><i hidden><b>X</b><br>Y</i> B</p>', "B"),
        # An unclosed inner element, and an unclosed field its parent ends.
        ("author", '<p class="author"><b>A B</p><p>not author</p>', "A B"),
        ("author", '<div><p class="author"><b>A</b> B</div><div>not author</div>', "A B"),
        # Nested fields each end with their own element.
        ("title", '<div class="title">T <span class="author">A</span> U</div>', "T A U"),
        ("author", '<div class="title">T <span class="author">A</span> U</div>', "A"),
        # The last non-empty match still wins; a void match has no text.
        ("title", '<p class="title">T</p><p class="title"> <img> </p><br class="title">', "T"),
    ],
)
def test_field_text_runs_to_the_end_of_its_own_element(field: str, markup: str, expected: str) -> None:
    (row,) = _rows(f'<li class="row">{markup} after</li> outside')
    assert getattr(row, field) == expected


def test_hidden_identifier_is_read_through_nested_and_void_elements() -> None:
    (row,) = _rows(f'<li class="row"><p class="isbn" hidden><b>ISBN</b><br>{ISBN}</p></li>')
    assert (row.identifier, row.identifier_error, row.text) == (ISBN, "", "")


def test_void_field_element_still_gives_its_identifier_attribute() -> None:
    (row,) = _rows(
        f'<li class="row"><input class="isbn" data-isbn="{ISBN}">text</li>', ranking_identifier_attribute="data-isbn"
    )
    assert (row.identifier, row.identifier_error) == (ISBN, "")


@pytest.mark.parametrize("void", ["<br>", "<br/>", '<img class="row">', "<input hidden>"])
def test_void_elements_change_neither_parents_nor_row_ends(void: str) -> None:
    rows = _rows(
        f'<ul class="list">{void}'
        + "".join(
            f'<li class="item">{void}<div class="box">{void}<p class="title">T{i}</p></div>{void}</li>{void}'
            for i in (1, 2)
        )
        + f"</ul>{void}outside",
        ranking_row_selector=".list > .item",
        ranking_title_selector=".item > .box > .title",
    )
    assert [(row.title, row.text) for row in rows] == [("T1", "T1"), ("T2", "T2")]


def test_void_row_element_opens_no_row() -> None:
    rows = _rows('<img class="row"><p class="title">Outside</p><li class="row"><p class="title">T</p></li>')
    assert [(row.title, row.text) for row in rows] == [("T", "T")]


def test_row_ends_with_its_own_element_after_an_unclosed_inner_element() -> None:
    rows = _rows(
        '<li class="row"><p class="title">One</li><p>between</p><li class="row"><p class="title">Two</li>',
    )
    assert [(row.title, row.text) for row in rows] == [("One", "One"), ("Two", "Two")]


@pytest.mark.parametrize("stray", ["</em>", "</article>", "</span>"])
def test_stray_end_tag_does_not_end_the_row_or_lose_its_parents(stray: str) -> None:
    """The tag is open nowhere, or only on an inline ancestor of the row."""
    rows = _rows(
        '<section><span class="list">'
        + "".join(
            f'<li class="item">{stray}<p class="title">T{i}{stray} U</p>{stray}<p class="author">A{i}</p></li>'
            for i in (1, 2)
        )
        + "</span></section>outside",
        ranking_row_selector=".list > .item",
    )
    assert [(row.title, row.author, row.text) for row in rows] == [
        ("T1 U", "A1", "T1 U A1"),
        ("T2 U", "A2", "T2 U A2"),
    ]


@pytest.mark.parametrize(
    ("links", "expected"),
    [
        ('<a class="link" href="/book/1"><img>Book</a>', ("https://books.example/book/1", "")),
        ('<a class="link" href="/book/1"><img>Book</a><a href="/other">x</a>', ("https://books.example/book/1", "")),
        ('<p class="link"><br><b>x<a href="/book/1"></a></p><a href="/y"></a>', ("https://books.example/book/1", "")),
        (
            '<p class="link"><b>x</b><br><a href="/book/1"></a><a href="/book/2"></a></p>',
            ("", "ranking row detail link is ambiguous"),
        ),
        # The scope ends with an ancestor's end tag, and with an implied end.
        ('<div><p class="link"><a href="/book/1"></a></div><a href="/y"></a>', ("https://books.example/book/1", "")),
        ('<p class="link"><a href="/book/1"></a><hr><a href="/y"></a>', ("https://books.example/book/1", "")),
        ('<img class="link"><a href="/book/1"></a>', ("", "ranking row detail link is missing")),
    ],
)
def test_detail_link_scope_ends_with_its_own_element(links: str, expected: tuple[str, str]) -> None:
    (row,) = ranking_rows(f'<li class="row">{links}</li>', DETAIL_SOURCE)
    assert (row.detail_url, row.detail_link_error) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        # Cells, with and without inner elements; a nested table ends nothing outside it.
        (
            "<table><tr class=row><td class=rank>1<td class=title><a>T</a><td class=author><a>A</a>"
            "<td class=price>9 EUR</tr></table>",
            ("1", "T", "A"),
        ),
        (
            "<table><tr class=row><td class=rank>1<td class=title>T<th class=author>A<td class=price>9 EUR</tr></table>",
            ("1", "T", "A"),
        ),
        (
            "<table><tr class=row><td class=title>T<table><tr><td>a<td>b<tr><td>c</table>U<td class=author>A</tr>",
            ("", "T a b c U", "A"),
        ),
        # Paragraphs, and the late end tag of one already ended.
        ("<div class=row><p class=title><a>T</a><p class=author><b>A</b></div>", ("", "T", "A")),
        ("<div class=row><p class=title>T<hr>x<p class=author>A<div>x</div></p>y</div>", ("", "T", "A")),
        (
            "<div class=row><p class=title>T<button><p>U<div>x</div></p></button>V</p><b class=author>A</b></div>",
            ("", "T U x V", "A"),
        ),
        ("<p class=row><b class=title>T</b><div class=author>A</div></p>", ("", "T", "A")),
        ("<div class=row><p hidden>x<div class=title>T</div><p class=author>A</div>", ("", "T", "A")),
        # Definition lists and list items; a nested list ends nothing outside it.
        ("<dl class=row><dt class=title><a>T</a><dd class=author><a>A</a></dl>", ("", "T", "A")),
        (
            "<dl class=row><dt class=title>T<dl><dt>a<dd>b</dl>U<dd class=author>A</dl>",
            ("", "T a b U", "A"),
        ),
        (
            "<div class=row><ul><li class=title>T<ul><li>a<li>b</ul>U<li class=author>A</ul></div>",
            ("", "T a b U", "A"),
        ),
        # Any heading end tag ends the open heading, also when the row's ancestor has that tag.
        ("<div class=row><h3 class=title>T</h2><p class=author>A</p></div>", ("", "T", "A")),
        ("<h2><div class=row><h3 class=title>T</h2>x<p class=author>A</p></div></h2>", ("", "T", "A")),
        # A heading start tag ends a heading that is the innermost open element, and no other.
        ("<div class=row><h3 class=title>T<h4 class=author>A</h4></div>", ("", "T", "A")),
        ("<div class=row><h3 class=title><span>T</span><h3><p class=author>A</p></div>", ("", "T", "A")),
        ("<div class=row><h3 class=title>T <span><h4>U</h4></span></h3><b class=author>A</b></div>", ("", "T U", "A")),
        # A table section ends the caption, cell, row or section before it; a row or cell ends the caption.
        (
            "<table class=row><thead class=title><tr><th>T</th></tr><tbody class=x><tr><td class=author>A</td></tr>"
            "</table>",
            ("", "T", "A"),
        ),
        (
            "<table class=row><thead class=title><tr><td>T</td></tr></thead><tbody class=author><tr><td>A</td></tr>"
            "<tfoot><tr><td>9 EUR</td></tr></table>",
            ("", "T", "A"),
        ),
        ("<table class=row><caption class=title>T<tbody><tr><td class=author>A</table>", ("", "T", "A")),
        ("<table class=row><caption class=title>T<tr><td class=author>A</table>", ("", "T", "A")),
        ("<table class=row><caption class=title>T<td class=author>A</table>", ("", "T", "A")),
        (
            "<table class=row><caption class=title>T<table><caption>a<tbody><tr><td>b<tfoot><tr><td>c</table>U"
            "<tbody class=author><tr><td>A<table><thead><tr><th>d<tbody><tr><td>e</table>B</table>",
            ("", "T a b c U", "A d e B"),
        ),
        # An omitted end tag is not implied through a template, noscript or foreignObject.
        (
            "<table><tr class=row><td class=title>T<template><tr><td>x</td></tr></template></td>"
            "<td class=author>A</td></tr></table>",
            ("", "T", "A"),
        ),
        (
            "<table><tr class=row><td class=title>T<template><td>x</td></template>U</td><td class=author>A</table>",
            ("", "T U", "A"),
        ),
        (
            "<li class=row><b class=title>T</b><template><li>x</li></template><b class=author>A</b></li>",
            ("", "T", "A"),
        ),
        (
            "<li class=row><p class=title>T<noscript><div>JS off</div></noscript></p><b class=author>A</b></li>",
            ("", "T", "A"),
        ),
        (
            "<div class=row><p class=title><svg><foreignObject><div>i</div></foreignObject></svg> T</p></div>",
            ("", "i T", ""),
        ),
        # A list item is not ended through another block.
        ("<li class=row><section><li>x</li></section><b class=author>A</b></li>", ("", "", "A")),
        ("<li class=row><article><li>x</li></article><b class=author>A</b></li>", ("", "", "A")),
        ("<li class=row><button><li>x</li></button><b class=author>A</b></li>", ("", "", "A")),
        ("<dl><dd class=row><section><dt>x</dt></section><b class=author>A</b></dd></dl>", ("", "", "A")),
        # An inline end tag does not end a block opened inside the inline element.
        ("<div class=row><a><div class=title>T</a> U</div></div>", ("", "T U", "")),
        ("<div class=row><span><div class=title>T</span> U</div></div>", ("", "T U", "")),
        # Void elements other than hr end nothing.
        ("<div class=row><p class=title>T<br>U<img>V<p class=author>A</div>", ("", "T U V", "A")),
        # A truncated page keeps what its open fields read.
        ("<div class=row><p class=author>A<p class=title><b>T</b>", ("", "T", "A")),
    ],
)
def test_omitted_end_tag_ends_the_field(html: str, expected: tuple[str, str, str]) -> None:
    (row,) = _rows(html)
    assert (row.rank, row.title, row.author) == expected


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            "<ul><li class=row><a class=title>T1</a></li><li class=row><a class=title>T2</a></ul>"
            "<div><ul><li class=row><a class=title>T3</a></li></ul></div>"
            "<ul><li class=row><a class=title>T4</a></li><li class=row><a class=title>T5</a></ul>",
            [("T1", "T1"), ("T2", "T2"), ("T3", "T3"), ("T4", "T4"), ("T5", "T5")],
        ),
        ("<ul><li class=row><p class=title><a>T</a><p class=author><b>A</b></ul>x", [("T", "T A")]),
        ("<ul><li class=row><b class=title>T<li class=row><b class=title>U</ul>x", [("T", "T"), ("U", "U")]),
        ("<ul><li class=row><b class=title>T</b><li>x</ul>", [("T", "T")]),
        (
            "<table><tbody><tr class=row><td class=title>T<tr class=row><td class=title>U</tbody></table>x",
            [("T", "T"), ("U", "U")],
        ),
        (
            "<table><tbody class=row><tr><td class=title>T</td></tr><tbody class=row><tr><td class=title>U</td></tr>"
            "</table>x",
            [("T", "T"), ("U", "U")],
        ),
        ("<tr><td class=row><b class=title>T</b><td class=row><b class=title>U</b></tr>x", [("T", "T"), ("U", "U")]),
        (
            "<dl><dt class=row><b class=title>T</b><dd>x<dt class=row><b class=title>U</b></dl>x",
            [("T", "T"), ("U", "U")],
        ),
        ("<div><p class=row><b class=title>T</b><p class=row><b class=title>U</b></div>x", [("T", "T"), ("U", "U")]),
        # A nested list, table or block belongs to the row.
        ("<ul><li class=row><b class=title>T</b><ul><li>a<li>b</ul>c<li>x</ul>", [("T", "T a b c")]),
        (
            "<table><tr class=row><td class=title>T<td><table><tr><td>a<tr><td>b</table>c<tr><td>x</table>",
            [("T", "T a b c")],
        ),
        ("<p class=row><b class=title>T</b><div>a<p>b</p></div><hr>c<p>x</p>", [("T", "T a b c")]),
        # The end tag of any block ancestor ends the row, as in a browser.
        ("<div><ul><li class=row><b class=title>T</b></div>a</ul>x", [("T", "T")]),
        ("<div><section class=row><b class=title>T</b></div>a</section>x", [("T", "T")]),
        ("<section><div><p class=row><b class=title>T</b></section>a</p></div>x", [("T", "T")]),
        (
            "<table><tbody><tr class=row><td class=title>T</table>a<table><tr class=row><td class=title>U</table>x",
            [("T", "T"), ("U", "U")],
        ),
        (
            "<ul><li><div class=row><b class=title>T1</b></li><li><div class=row><b class=title>T2</b></div></li>"
            "<li><div class=row><b class=title>T3</b></div></li></ul>",
            [("T1", "T1"), ("T2", "T2"), ("T3", "T3")],
        ),
        (
            "<ul><li><div class=row><b class=title>T1</b><li><div class=row><b class=title>T2</b></ul>x",
            [("T1", "T1"), ("T2", "T2")],
        ),
        # An end tag does not reach out of a cell, a nested list or a template.
        ("<div><table><tr class=row><td><b class=title>T</b></div>a</table>x", [("T", "T a")]),
        ("<ul><li class=row><b class=title>T</b><ul></li>a</ul>b</li></ul>x", [("T", "T a b")]),
        ("<div><div class=row><b class=title>T</b><template></div></div></template>a</div>x", [("T", "T a")]),
        ("<div class=row><noscript><table></noscript><b class=title>T</b></div>x", [("T", "T")]),
        # A paragraph in the row does not reach an unclosed paragraph around it.
        ("<p>a<li class=row><b class=title>T</b><p>b<div>c</div></li>x", [("T", "T b c")]),
        # A block inside a paragraph stays part of the row in that paragraph.
        ("<p><span class=row><b class=title>T</b><div>a</div></span></p>x", [("T", "T a")]),
    ],
)
def test_omitted_end_tag_ends_the_row(html: str, expected: list[tuple[str, str]]) -> None:
    assert [(row.title, row.text) for row in _rows(html)] == expected

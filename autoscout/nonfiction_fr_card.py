"""The Nonfiction.fr review page's book card, read the same way everywhere.

The collector finds its books in this card, and the grounded
description stage reads the same card on a fetched review page (issue
#1251), so both use this one parser and never disagree about what the card
says. The module is kept free of collector imports so the description stage
can use it without loading the collector registry.
"""

from __future__ import annotations

import html
import re
from typing import Any


def _card_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def nonfiction_fr_book_blocks(markup: str) -> list[dict[str, Any]]:
    """Return one metadata dict per book block in the review's book card.

    A joint review card holds one container per reviewed book. When those
    containers are present, each starts a book: a container with exactly one ``<h6>``
    title is that book, and a container with no title or several titles
    cannot be attributed to one book, so it yields incomplete blocks rather
    than lending its authors or facts to a neighbour. A card without identified
    book containers falls back to the titles: everything from one ``<h6>``
    up to the next (or the end of the card) belongs to that book, and content
    before the first ``<h6>`` belongs to no book. Fields a block does not carry stay
    empty so the caller can fail closed per book instead of per article.
    """
    book_card = re.search(
        r"<aside\b[^>]*class=[\"'][^\"']*\bpost-content__book\b[^\"']*[\"'][^>]*>(.*?)</aside>",
        markup,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not book_card:
        return []
    card = book_card.group(1)
    containers = _nonfiction_fr_book_containers(card)
    if not containers:
        headings = list(_NONFICTION_FR_TITLE.finditer(card))
        return [
            _nonfiction_fr_book_block(
                _card_text(heading.group(1)),
                card[heading.end() : headings[index + 1].start() if index + 1 < len(headings) else len(card)],
            )
            for index, heading in enumerate(headings)
        ]
    blocks: list[dict[str, Any]] = []
    for segment in containers:
        titles = list(_NONFICTION_FR_TITLE.finditer(segment))
        if len(titles) == 1:
            blocks.append(_nonfiction_fr_book_block(_card_text(titles[0].group(1)), segment))
        elif len(titles) > 1:
            blocks.extend(_nonfiction_fr_book_block(_card_text(title.group(1)), "") for title in titles)
        else:
            blocks.append(_nonfiction_fr_book_block("", segment))
    return blocks


_NONFICTION_FR_TITLE = re.compile(r"<h6\b[^>]*>(.*?)</h6>", flags=re.IGNORECASE | re.DOTALL)
_NONFICTION_FR_DIV_TAG = re.compile(r"</?div\b[^>]*>", flags=re.IGNORECASE)


def _nonfiction_fr_book_containers(card: str) -> list[str]:
    """Extract the site's book-card divs without treating inner images as books."""
    stack: list[tuple[int, bool]] = []
    found: list[tuple[int, int]] = []
    for match in _NONFICTION_FR_DIV_TAG.finditer(card):
        if match.group().startswith("</"):
            if not stack:
                continue
            start, is_book = stack.pop()
            if is_book:
                found.append((start, match.end()))
            continue
        class_match = re.search(r"\sclass\s*=\s*[\"']([^\"']*)[\"']", match.group(), flags=re.IGNORECASE)
        classes = set(class_match.group(1).split()) if class_match else set()
        stack.append((match.start(), "flex" in classes))
    found.sort()
    selected: list[tuple[int, int]] = []
    for start, end in found:
        if not selected or start >= selected[-1][1]:
            selected.append((start, end))
    return [card[start:end] for start, end in selected]


def _nonfiction_fr_book_block(title: str, segment: str) -> dict[str, Any]:
    authors = [
        _card_text(value)
        for value in re.findall(
            r"<a\b[^>]*href=[\"'][^\"']*fiche-auteur[^\"']*[\"'][^>]*>(.*?)</a>",
            segment,
            flags=re.IGNORECASE | re.DOTALL,
        )
    ]
    facts = [
        _card_text(value)
        for value in re.findall(
            r"<p\b[^>]*class=[\"'][^\"']*\bf-pn\b[^\"']*[\"'][^>]*>(.*?)</p>",
            segment,
            flags=re.IGNORECASE | re.DOTALL,
        )
    ]
    years = [fact for fact in facts if re.fullmatch(r"(?:19|20)\d{2}", fact)]
    page_counts = [fact for fact in facts if re.fullmatch(r"\d+\s+pages?", fact, flags=re.IGNORECASE)]
    if len(years) > 1 or len(page_counts) > 1:
        # A book has one year and one page count, so a repeat means the
        # block holds more than one book's facts: fail closed.
        facts = []
    publication_year = next((fact for fact in facts if re.fullmatch(r"(?:19|20)\d{2}", fact)), "")
    publisher = next(
        (
            fact
            for fact in facts
            if fact != publication_year and not re.fullmatch(r"\d+\s+pages?", fact, flags=re.IGNORECASE)
        ),
        "",
    )
    return {
        "title": title,
        "primary_authors": [author for author in authors if author],
        "publication_year": publication_year,
        "publisher": publisher,
    }


def is_complete_nonfiction_fr_book(block: dict[str, Any]) -> bool:
    """Say whether a book block carries the full Source Mention identity."""
    return bool(block["title"] and block["primary_authors"] and block["publication_year"] and block["publisher"])

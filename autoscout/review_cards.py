"""The review cards snapshot and its read side for a remote client (#1198).

``render-review`` writes, beside the review, one JSON file of the cards it
rendered: the review cards snapshot. It holds only what the HTML card shows
the editor, as data, in review order. The read side answers small paged
queries from that file alone (one card by Candidate ID, a search text, the
cards new since a marker), so it opens no State Store, takes no lock, writes
nothing and works while a weekly run is in progress.

The snapshot is per machine and never committed: by default it lives in the
Git-ignored ``data/review-cards/``, one file per state directory, named the way
the State Store names its database plus a digest of the directory's path. ``AUTOSCOUT_REVIEW_CARDS_DIR`` moves it
(the test suite keeps each test's snapshots in its own directory).
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import hashlib
import json
import os
import re
import tempfile
import unicodedata
import uuid
from collections.abc import Callable
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC
from datetime import date
from datetime import datetime
from pathlib import Path
from typing import Any

from autoscout.amazon_list_presentation import DETAIL_LABEL as AMAZON_LISTS_LABEL
from autoscout.amazon_list_presentation import amazon_list_lines
from autoscout.book_numbers import parse_book_number
from autoscout.housedb_catalogue_presentation import DETAIL_LABEL as OURHOUSE_CATALOGUE_LABEL
from autoscout.housedb_catalogue_presentation import ourhouse_catalogue_short_mark
from autoscout.housedb_catalogue_presentation import format_ourhouse_catalogue
from autoscout.housedb_rights_presentation import DETAIL_LABEL as OURHOUSE_RIGHTS_LABEL
from autoscout.housedb_rights_presentation import ourhouse_rights_short_mark
from autoscout.housedb_rights_presentation import format_ourhouse_rights_request
from autoscout.evidence_links import LIST_PAGE
from autoscout.evidence_links import row_source_link
from autoscout.fit_scores import fit_score_text
from autoscout.html_review import EDITOR_DECISION
from autoscout.html_review import archive_line_text
from autoscout.html_review import lead_buyer_text
from autoscout.html_review import linkable_url
from autoscout.html_review import risk_lines
from autoscout.html_review import shows_english_title
from autoscout.html_review import source_flag
from autoscout.html_review import source_short_name
from autoscout.html_review import source_trial_text
from autoscout.original_edition_presentation import format_original_edition
from autoscout.repository_root import repository_root
from autoscout.review_dates import added_date
from autoscout.review_dates import added_on_run_date
from autoscout.review_dates import date_sections
from autoscout.review_dates import return_date
from autoscout.review_dates import updated_mark_text
from autoscout.review_presentation import review_context
from autoscout.review_presentation import visible_risk_coverage_review_text
from autoscout.rights_holder_presentation import DETAIL_LABEL as RIGHTS_HOLDER_LABEL
from autoscout.rights_holder_presentation import rights_holder_record_of
from autoscout.russian_edition_presentation import format_russian_edition
from autoscout.russian_edition_presentation import russian_edition_mark_status
from autoscout.russian_edition_presentation import russian_edition_short_mark
from autoscout.state_store.sqlite_location import state_dir_file_stem
from autoscout.title_evidence import clean_title
from autoscout.title_evidence import format_editor_english_author_display
from autoscout.title_evidence import format_editor_english_title
from autoscout.title_evidence import without_english_display_label
from autoscout.visible_risk_coverage import VISIBLE_RISK_SCREEN_COVERAGE_FIELD
from autoscout.work_age import format_work_age

SCHEMA_VERSION = 1
CARDS_DIR_ENV = "AUTOSCOUT_REVIEW_CARDS_DIR"
DEFAULT_CARDS_DIR = Path("data") / "review-cards"
SNAPSHOT_SUFFIX = ".json"

DEFAULT_PAGE_SIZE = 10
MAX_PAGE_SIZE = 20

# The fields of one card. The snapshot holds these and nothing else, so a
# new review row field never reaches a remote client by default.
CARD_FIELDS: tuple[str, ...] = (
    "candidate_id",
    "short_candidate_id",
    "number",
    "title",
    "english_title",
    "authors",
    "english_author",
    "publisher",
    "publication_year",
    "date_added",
    "new_in_latest_run",
    "updated_mark",
    "priority",
    "fit_score",
    "signal_count",
    "description",
    "description_status",
    "rights_deal",
    "rights_lead",
    "rights_lead_only",
    "original_edition",
    "russian_edition",
    "russian_edition_mark",
    "ourhouse_catalogue",
    "ourhouse_catalogue_mark",
    "ourhouse_rights_request",
    "ourhouse_rights_request_mark",
    "rights_holder_record",
    "amazon_lists",
    "source",
    "source_column",
    "links",
    "shop_links",
    "editor_status",
    "editor_status_label",
    "editor_note",
    "editor_return_date",
    "earlier_edition_decisions",
    "author_other_books",
    "withheld_editions",
    "english_title_sources",
    "work_age",
    "updated_on",
    "archive",
    "context",
    "risk_screening",
    "risk_category",
    "risk_reasoning",
    "risk_comment",
    "risk_evidence_url",
    "description_depth",
    "description_provenance",
    "description_identity_note",
    "description_stage_reason",
    "prominence",
    "prominence_claim_type",
    "prominence_evidence_urls",
    "hero_context",
    "why_in_list",
    "signal_summary",
)

# The Russian label of each card field the HTML card shows as a labelled
# detail line («Автор: ...»). Fields of the card's summary row have none.
CARD_FIELD_LABELS: dict[str, str] = {
    "description": "Описание",
    "description_status": "Статус описания",
    "earlier_edition_decisions": "Другое издание",
    "author_other_books": "Другие книги автора",
    "withheld_editions": "Другие издания",
    "title": "Полное название",
    "authors": "Автор",
    "english_title": "Английское название",
    "english_title_sources": "Источники названия",
    "original_edition": "Оригинал",
    "russian_edition": "Русское издание",
    "ourhouse_catalogue": OURHOUSE_CATALOGUE_LABEL,
    "ourhouse_rights_request": OURHOUSE_RIGHTS_LABEL,
    "rights_holder_record": RIGHTS_HOLDER_LABEL,
    "amazon_lists": AMAZON_LISTS_LABEL,
    "english_author": "Английское имя автора",
    "publisher": "Издательство / год",
    "publication_year": "Издательство / год",
    "work_age": "Возраст произведения",
    "rights_deal": "Сделка о правах",
    "updated_on": "Обновлено",
    "archive": "Архив",
    "context": "Контекст",
    "risk_screening": "Проверка риска",
    "risk_category": "Категория риска",
    "risk_reasoning": "Обоснование риска",
    "risk_comment": "Комментарий о риске",
    "risk_evidence_url": "Источник риска",
    "description_depth": "Глубина описания",
    "description_provenance": "Источники описания",
    "description_identity_note": "Замечание о соответствии",
    "description_stage_reason": "Причина проверки описания",
    "prominence": "Проминентность",
    "prominence_claim_type": "Тип проминентности",
    "prominence_evidence_urls": "URL доказательства проминентности",
    "hero_context": "Контекст героя",
    "why_in_list": "Почему в списке",
    "signal_summary": "Сводка сигналов",
    "source": "Основной источник",
    "links": "Ссылки",
    "shop_links": "Где купить",
    "editor_note": "Заметка редактора",
    "editor_return_date": "Вернуться к книге",
    "short_candidate_id": "ID",
}

# Result statuses.
OK = "ok"
NOT_FOUND = "not_found"
REFUSED = "refused"
UNAVAILABLE = "unavailable"

# Reason codes of a refused query or an unavailable snapshot.
SNAPSHOT_MISSING = "review_cards_missing"
SNAPSHOT_UNREADABLE = "review_cards_unreadable"
SNAPSHOT_SCHEMA_UNKNOWN = "review_cards_schema_unknown"
SEARCH_HAS_NO_WORDS = "search_has_no_words"
ID_WITH_OTHER_CRITERIA = "id_with_other_criteria"
NUMBER_WITH_OTHER_CRITERIA = "number_with_other_criteria"
NUMBER_INVALID = "number_invalid"
PAGE_SIZE_INVALID = "page_size_invalid"
CURSOR_INVALID = "cursor_invalid"
CURSOR_STALE = "cursor_stale"
SINCE_INVALID = "since_invalid"

# Why a snapshot is stale: the review on this machine is not the one it was built with.
REVIEW_RENDERED_SINCE = "review_rendered_since"
REVIEW_NOT_FOUND = "review_not_found"
REVIEW_NOT_RECORDED = "review_not_recorded"
SNAPSHOT_NOT_REBUILT = "snapshot_not_rebuilt"

_WORD = re.compile(r"\w+", re.UNICODE)
_FULL_DIGEST = re.compile(r"[0-9a-f]{24}")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_WHOLE_NUMBER = re.compile(r"[+-]?[0-9]+")


def snapshot_path(state_dir: Path) -> Path:
    """The review cards snapshot of *state_dir* on this machine.

    The readable stem joins path parts with ``--``, so ``runs/a/b`` and
    ``runs/a--b`` would share it; a digest of the resolved path keeps their
    snapshots apart.
    """
    configured = os.environ.get(CARDS_DIR_ENV, "").strip()
    directory = Path(configured).expanduser() if configured else DEFAULT_CARDS_DIR
    if not directory.is_absolute():
        directory = repository_root() / directory
    digest = hashlib.sha256(state_dir.resolve().as_posix().encode("utf-8")).hexdigest()[:12]
    stem = state_dir_file_stem(state_dir)
    # Outside the repository the stem already ends with this digest.
    name = stem if stem.endswith(f"-{digest}") else f"{stem}-{digest}"
    return directory / f"{name}{SNAPSHOT_SUFFIX}"


# --- The snapshot, written at render time -------------------------------------


def _text(value: Any) -> str:
    return str(value or "").strip()


def _linkable(values: Iterable[Any]) -> list[str]:
    """The values the HTML card links; one it shows only as text is no URL for a client."""
    return [url for url in (linkable_url(value) for value in values) if url]


def _split_links(value: Any) -> list[str]:
    return _linkable(_text(value).split(" | "))


class CardFieldsMismatch(ValueError):
    """A built card's fields differ from ``CARD_FIELDS``: the builder and the allowlist disagree."""


def build_card(row: Mapping[str, Any], run_date: str) -> dict[str, Any]:
    """One card: what the HTML card shows the editor, from the same row fields and helpers."""
    row = dict(row)
    status = _text(row.get("editor_status"))
    decision = EDITOR_DECISION.get(status)
    original_text, original_url, original_label = format_original_edition(row)
    russian_text, russian_url, russian_label = format_russian_edition(row)
    russian_edition: dict[str, Any] | None = None
    if russian_text:
        record = row["russian_edition"]
        confirmed = russian_edition_mark_status(row) == "confirmed"
        russian_edition = {
            "text": russian_text,
            "title": " ".join(str(record["russian_title"]).split()),
            # The card names the publisher and year of a confirmed edition only.
            "publisher": " ".join(str(record["publisher"]).split()) if confirmed else "",
            "year": "" if not confirmed or record["year"] is None else str(record["year"]),
            "url": linkable_url(russian_url),
            "link_label": russian_label,
        }
    source_name = _text(row.get("source"))
    source_url = _text(row.get("source_url"))
    source_link = row_source_link(row)
    short_name = source_short_name(row)
    shop_links = []
    if _text(row.get("shop_url")):
        shop_links.append(
            {"label": "BookFinder", "url": linkable_url(row.get("shop_url")), "isbn": _text(row.get("shop_isbn"))}
        )
        if _text(row.get("iberlibro_url")):
            shop_links.append({"label": "IberLibro", "url": linkable_url(row.get("iberlibro_url"))})
    english_title_sources = row.get("english_title_sources", [])
    risk_category, risk_reasoning = risk_lines(row)
    card: dict[str, Any] = {
        "candidate_id": _text(row.get("candidate_id")),
        "short_candidate_id": _text(row.get("short_candidate_id")),
        # The book's permanent number (#1246); None for a book without one, never its place in the review.
        "number": row.get("book_number"),
        "title": clean_title(row.get("title", "")),
        "english_title": format_editor_english_title(row) if shows_english_title(row) else "",
        "authors": _text(row.get("authors")),
        "english_author": (
            format_editor_english_author_display(row) if _text(row.get("english_author_display")) else ""
        ),
        "publisher": _text(row.get("publisher")),
        "publication_year": _text(row.get("publication_year")),
        "date_added": added_date(row),
        "new_in_latest_run": added_on_run_date(row, run_date),
        "updated_mark": updated_mark_text(row, run_date),
        "priority": _text(row.get("priority")),
        "fit_score": fit_score_text(row.get("fit_score")),
        "signal_count": _text(row.get("signal_count")),
        "description": _text(row.get("description")),
        "description_status": _text(row.get("description_status")),
        "rights_deal": _text(row.get("rights_deal")),
        "rights_lead": lead_buyer_text(row),
        # The flag that places the card in the rights-leads tab, buyer named or not.
        "rights_lead_only": bool(row.get("rights_lead_only")),
        "original_edition": (
            {"text": original_text, "url": linkable_url(original_url), "link_label": original_label}
            if original_text
            else None
        ),
        "russian_edition": russian_edition,
        # Under the title in the summary row, so a finding shows on the closed card (#1181).
        "russian_edition_mark": russian_edition_short_mark(row) if russian_text else "",
        # Ourhouse's catalogue in Housedb (#1240): the book or its author, and the short mark of a book it has.
        "ourhouse_catalogue": format_ourhouse_catalogue(row),
        "ourhouse_catalogue_mark": ourhouse_catalogue_short_mark(row),
        # Ourhouse's rights request (#1241): Housedb's status with its dates, and the short mark of a few statuses.
        "ourhouse_rights_request": format_ourhouse_rights_request(row),
        "ourhouse_rights_request_mark": ourhouse_rights_short_mark(row),
        # How the book's rights holder has answered Ourhouse (#1257), built by the renderer.
        "rights_holder_record": rights_holder_record_of(row),
        # The Amazon List Mark (#1323): one line a marketplace, [] for a book without a mark.
        "amazon_lists": amazon_list_lines(row, run_date),
        # The source line's link (#1204): the book's page on the source, or the list it was read from,
        # which the HTML card marks «(страница списка)».
        "source": (
            {
                "name": source_name or source_url,
                "url": linkable_url(source_link.url),
                "is_list_page": source_link.kind == LIST_PAGE,
            }
            if source_name or source_url
            else None
        ),
        # The source column of the card's summary row: the short name, its
        # flag and, for a Probation Source, the trial mark of its tooltip.
        "source_column": (
            {"short_name": short_name, "flag": source_flag(row), "trial": source_trial_text(row, run_date)}
            if short_name
            else None
        ),
        "links": _split_links(row.get("links")),
        "shop_links": shop_links,
        "editor_status": status if decision else "",
        "editor_status_label": decision[1] if decision else "",
        "editor_note": _text(row.get("editor_note")),
        # The ISO day to come back to a watched book (#1203), "" without one.
        "editor_return_date": return_date(row),
        "earlier_edition_decisions": [str(text) for text in row.get("earlier_edition_decisions") or []],
        "author_other_books": [str(text) for text in row.get("author_other_books") or []],
        "withheld_editions": [str(text) for text in row.get("withheld_editions") or []],
        "english_title_sources": (
            _linkable(english_title_sources)
            if shows_english_title(row) and isinstance(english_title_sources, list)
            else []
        ),
        "work_age": format_work_age(row),
        "updated_on": _text(row.get("last_material_change_date")),
        "archive": archive_line_text(row),
        "context": review_context(row.get("review_context")),
        "risk_screening": visible_risk_coverage_review_text(row.get(VISIBLE_RISK_SCREEN_COVERAGE_FIELD)),
        "risk_category": risk_category,
        "risk_reasoning": risk_reasoning,
        "risk_comment": _text(row.get("risk_comment")),
        "risk_evidence_url": linkable_url(row.get("risk_evidence_url")),
        "description_depth": _text(row.get("description_depth_status")),
        "description_provenance": _text(row.get("description_provenance_label")),
        "description_identity_note": _text(row.get("description_identity_note")),
        "description_stage_reason": _text(row.get("description_stage_reason")),
        "prominence": _text(row.get("prominence")),
        "prominence_claim_type": _text(row.get("prominence_claim_type")),
        "prominence_evidence_urls": _split_links(row.get("prominence_evidence_url")),
        "hero_context": _text(row.get("autobiographical_subject_context_warning")),
        "why_in_list": _text(row.get("why_entered")),
        "signal_summary": _text(row.get("signal_summary")),
    }
    if tuple(card) != CARD_FIELDS:
        raise CardFieldsMismatch(f"card fields {tuple(card)} differ from CARD_FIELDS")
    return card


def build_snapshot(
    rows: Iterable[Mapping[str, Any]],
    *,
    run_date: str,
    operation_id: str,
    redirects: Mapping[str, str],
    review_html: Path,
    review_html_text: str,
    written_at: str | None = None,
    retired_numbers: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    """The snapshot of the rendered *rows*, in the order the review lists them (newest date first).

    *review_html* is the ``weekly-review.html`` the render has just written and
    *review_html_text* the page it wrote there. The snapshot records the path
    and the digest of that page, never of the file as it is now: another
    render may have replaced it since, and its digest would make these cards
    pass for that render's. The read side then reports this snapshot as stale.

    *retired_numbers* are the book numbers a merge set aside, each with the
    surviving Candidate ID it names (#1246).
    """
    ordered = [row for section in date_sections([dict(row) for row in rows]) for row in section.rows]
    cards = [build_card(row, run_date) for row in ordered]
    visible = {card["candidate_id"] for card in cards}
    return {
        "schema_version": SCHEMA_VERSION,
        "run_date": run_date,
        "operation_id": operation_id,
        # A new value per render, so a cursor from an earlier render is never reused.
        "snapshot_id": uuid.uuid4().hex,
        "written_at": written_at or datetime.now(UTC).replace(microsecond=0).isoformat(),
        "review_html_path": str(review_html.resolve()),
        "review_html_sha256": hashlib.sha256(review_html_text.encode("utf-8")).hexdigest(),
        "card_count": len(cards),
        # Retired Candidate IDs whose surviving card is in the review, so an
        # old ID still names its book.
        "redirects": {old: new for old, new in sorted(redirects.items()) if new in visible and old not in visible},
        # Book numbers a merge set aside whose surviving card is in the review,
        # so an old number still names its book (#1246).
        "retired_numbers": {
            str(number): survivor for number, survivor in sorted((retired_numbers or {}).items()) if survivor in visible
        },
        "cards": cards,
    }


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def rebuild_failure_path(path: Path) -> Path:
    """The marker beside the snapshot at *path* of a render that could not rebuild it."""
    return path.with_name(f"{path.stem}.failed{SNAPSHOT_SUFFIX}")


def write_snapshot(path: Path, snapshot: Mapping[str, Any]) -> None:
    """Replace the snapshot at *path* whole, then remove the marker of an earlier failed rebuild."""
    _replace_whole(path, snapshot)
    rebuild_failure_path(path).unlink(missing_ok=True)


def record_rebuild_failure(state_dir: Path, error: BaseException) -> None:
    """Best effort: mark the snapshot of *state_dir* as not rebuilt by the render that just failed to.

    The review that render wrote may be byte-identical to the one the old
    snapshot names, or written to another output directory, so the digest
    comparison alone would pass the old cards for current ones. A failure to
    write the marker is ignored: the render has already printed its failure.
    """
    with contextlib.suppress(Exception):
        _replace_whole(
            rebuild_failure_path(snapshot_path(state_dir)),
            {
                "failed_at": datetime.now(UTC).replace(microsecond=0).isoformat(),
                "error_type": type(error).__name__,
            },
        )


def _replace_whole(path: Path, value: Mapping[str, Any]) -> None:
    """Write *value* as JSON to *path* whole: a temporary file beside it, then a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(value, ensure_ascii=False, indent=1) + "\n"
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


# --- The read side -------------------------------------------------------------


@dataclass(frozen=True)
class CardQuery:
    """What a client asks for. Every field is optional; an empty query lists the newest cards."""

    candidate_id: str | None = None
    # A book's permanent number (#1246), or the command line's raw text.
    number: int | str | None = None
    search: str | None = None
    since: str | None = None
    undecided: bool = False
    # A number, or the command line's raw text, which the read side parses
    # so a value that is not a whole number is refused like any other.
    page_size: int | str | None = None
    cursor: str | None = None


def search_words(text: str) -> list[str]:
    """The words of *text* as search compares them: case and diacritics ignored (so Cyrillic yo reads as ye)."""
    folded = unicodedata.normalize("NFKD", str(text).casefold())
    plain = "".join(character for character in folded if not unicodedata.combining(character))
    return _WORD.findall(plain)


def _card_search_words(card: Mapping[str, Any]) -> set[str]:
    russian = card.get("russian_edition") or {}
    original = card.get("original_edition") or {}
    fields = (
        card.get("title", ""),
        # The English title and author are searched without their display label.
        without_english_display_label(str(card.get("english_title", ""))),
        # A confirmed English original replaces a redundant English-title
        # line, so the English title the editor sees may be only here.
        original.get("text", ""),
        card.get("authors", ""),
        without_english_display_label(str(card.get("english_author", ""))),
        russian.get("title", ""),
        russian.get("publisher", ""),
    )
    return {word for field in fields for word in search_words(str(field))}


def _matches_words(words: Iterable[str], card_words: set[str]) -> bool:
    """Every query word begins a word of the card, so "harar" finds "Harari"."""
    return all(any(card_word.startswith(word) for card_word in card_words) for word in words)


def _refused(reason_code: str, **extra: Any) -> dict[str, Any]:
    return {"status": REFUSED, "reason_code": reason_code, **extra}


# The card fields that hold an object or null; the read side looks inside the
# editions to search them.
_OBJECT_FIELDS = ("original_edition", "russian_edition", "source", "source_column")


# Fields added after snapshots of schema 1 were first written (#1323, #1257, #1240, #1202): until the next render a stored
# card may lack them, and the answer then gives each the value a card without that line has.
_LATER_FIELDS: dict[str, Any] = {
    "amazon_lists": [],
    "rights_holder_record": "",
    "ourhouse_catalogue": "",
    "ourhouse_catalogue_mark": "",
    "author_other_books": [],
}


def _with_later_fields(card: Mapping[str, Any]) -> dict[str, Any]:
    """*card* with every later field in its place among the card fields, its empty value when it is not stored."""
    missing = {field for field in _LATER_FIELDS if field not in card}
    if not missing:
        return dict(card)
    ordered = {
        field: (_LATER_FIELDS[field] if field in missing else card[field])
        for field in CARD_FIELDS
        if field in card or field in missing
    }
    return {**ordered, **{key: value for key, value in card.items() if key not in ordered}}


def _is_card(card: Any) -> bool:
    return (
        isinstance(card, dict)
        and isinstance(card.get("candidate_id"), str)
        and all(card.get(field) is None or isinstance(card[field], dict) for field in _OBJECT_FIELDS)
    )


def _load_snapshot(path: Path) -> dict[str, Any]:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {"status": UNAVAILABLE, "reason_code": SNAPSHOT_MISSING}
    except OSError:
        return {"status": UNAVAILABLE, "reason_code": SNAPSHOT_UNREADABLE}
    try:
        snapshot = json.loads(data.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"status": UNAVAILABLE, "reason_code": SNAPSHOT_UNREADABLE}
    if not isinstance(snapshot, dict):
        return {"status": UNAVAILABLE, "reason_code": SNAPSHOT_UNREADABLE}
    if snapshot.get("schema_version") != SCHEMA_VERSION:
        return {"status": UNAVAILABLE, "reason_code": SNAPSHOT_SCHEMA_UNKNOWN}
    cards = snapshot.get("cards")
    redirects = snapshot.get("redirects", {})
    if (
        not isinstance(cards, list)
        or not all(_is_card(card) for card in cards)
        or not isinstance(redirects, dict)
        or not isinstance(snapshot.get("retired_numbers", {}), dict)
        or not isinstance(snapshot.get("run_date"), str)
    ):
        return {"status": UNAVAILABLE, "reason_code": SNAPSHOT_UNREADABLE}
    return snapshot


def staleness(snapshot: Mapping[str, Any]) -> str:
    """Why *snapshot* no longer matches the review on this machine, or "" when it does.

    A render that wrote the review but could not write a new snapshot leaves
    the previous one in place; the review it describes is then not the one
    on disk. Compared by content, so a checkout that only touches the file's
    time does not count.
    """
    recorded_path = str(snapshot.get("review_html_path", ""))
    recorded_digest = str(snapshot.get("review_html_sha256", ""))
    if not recorded_path or not recorded_digest:
        return REVIEW_NOT_RECORDED
    try:
        digest = _file_sha256(Path(recorded_path))
    except OSError:
        return REVIEW_NOT_FOUND
    return "" if digest == recorded_digest else REVIEW_RENDERED_SINCE


def _is_calendar_date(text: str) -> bool:
    if not _ISO_DATE.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _page_size_of(text: str) -> int | None:
    """The page size *text* asks for, or None when it is not a whole number.

    Decided from the digits, so a value too long for ``int`` reads as above
    the maximum (or, negative, as below 1) without converting it.
    """
    text = text.strip()
    if not _WHOLE_NUMBER.fullmatch(text):
        return None
    negative = text.startswith("-")
    digits = text.lstrip("+-").lstrip("0") or "0"
    if len(digits) > len(str(MAX_PAGE_SIZE)):
        return -1 if negative else MAX_PAGE_SIZE + 1
    return -int(digits) if negative else int(digits)


def _snapshot_token(snapshot: Mapping[str, Any]) -> str:
    return str(snapshot.get("snapshot_id", ""))[:16]


def _query_token(query: CardQuery) -> str:
    basis = json.dumps(
        [" ".join(search_words(query.search or "")), (query.since or "").strip(), bool(query.undecided)],
        ensure_ascii=False,
    )
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:16]


def _encode_cursor(offset: int, query: str, snapshot: str) -> str:
    raw = json.dumps({"o": offset, "q": query, "s": snapshot}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> dict[str, Any] | None:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return None
    if (
        not isinstance(value, dict)
        or not isinstance(value.get("o"), int)
        or isinstance(value.get("o"), bool)
        or value["o"] < 0
        or not isinstance(value.get("q"), str)
        or not isinstance(value.get("s"), str)
    ):
        return None
    return value


def _find_by_id(snapshot: Mapping[str, Any], wanted: str) -> tuple[dict[str, Any] | None, str]:
    """(card, redirected_from) for a full Candidate ID or the short ID the review prints; (None, "") otherwise.

    The review's short ID is unique across Candidate History and the retired
    IDs (#851), so it names one card exactly. Any other tail of a digest may be
    a short ID an older review printed for a book now hidden, so it names none.
    """
    text = wanted.strip().casefold()
    cards_by_id = {card["candidate_id"].casefold(): card for card in snapshot["cards"]}
    if text.startswith("candidate-") or _FULL_DIGEST.fullmatch(text):
        full = "candidate-" + text.removeprefix("candidate-")
        if full in cards_by_id:
            return cards_by_id[full], ""
        redirects = {str(old).casefold(): str(new) for old, new in snapshot.get("redirects", {}).items()}
        target = cards_by_id.get(redirects.get(full, "").casefold())
        return (target, str(full)) if target is not None else (None, "")
    for card in snapshot["cards"]:
        if text and str(card.get("short_candidate_id", "")).casefold() == text:
            return card, ""
    return None, ""


def _number_of(value: int | str) -> int | None:
    """The positive whole number *value* names, or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    return parse_book_number(value)


def _find_by_number(snapshot: Mapping[str, Any], number: int) -> tuple[dict[str, Any] | None, int | None]:
    """(card, retired number) for a book number the review shows or a merge set aside; (None, None) otherwise."""
    for card in snapshot["cards"]:
        if card.get("number") == number:
            return card, None
    survivor = str(snapshot.get("retired_numbers", {}).get(str(number), ""))
    for card in snapshot["cards"]:
        if survivor and card["candidate_id"] == survivor:
            return card, number
    return None, None


def read_cards(
    state_dir: Path,
    query: CardQuery,
    *,
    pending_decisions: Callable[[], Iterable[str]] | None = None,
) -> dict[str, Any]:
    """Answer *query* from the review cards snapshot of *state_dir*, one page at most.

    *pending_decisions*, when given, returns the Candidate IDs whose decision
    was sent but not yet applied (#1197); those cards carry
    ``decision_sent_not_applied: true``.
    """
    path = snapshot_path(state_dir)
    snapshot = _load_snapshot(path)
    if "cards" not in snapshot:
        return snapshot
    # A later render that could not rebuild the snapshot outranks the digest:
    # its review may be byte-identical, or written to another output directory.
    stale_reason = SNAPSHOT_NOT_REBUILT if rebuild_failure_path(path).exists() else staleness(snapshot)
    header = {
        "marker": snapshot["run_date"],
        "run_date": snapshot["run_date"],
        "written_at": str(snapshot.get("written_at", "")),
        # The cards are still returned; they describe an earlier render.
        "stale": bool(stale_reason),
        "stale_reason": stale_reason or None,
        "field_labels": CARD_FIELD_LABELS,
    }
    page_size: Any = DEFAULT_PAGE_SIZE if query.page_size is None else query.page_size
    if isinstance(page_size, str):
        page_size = _page_size_of(page_size)
    if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
        return {**_refused(PAGE_SIZE_INVALID), **header}
    clamped = page_size > MAX_PAGE_SIZE
    page_size = min(page_size, MAX_PAGE_SIZE)
    redirects = {str(old): str(new) for old, new in snapshot.get("redirects", {}).items()}
    pending: set[str] = set()
    if pending_decisions is not None:
        pending = {redirects.get(str(identifier), str(identifier)) for identifier in pending_decisions()}

    def present(card: Mapping[str, Any]) -> dict[str, Any]:
        return {**_with_later_fields(card), "decision_sent_not_applied": card["candidate_id"] in pending}

    def page_answer(
        status: str, total: int, cards: list[dict[str, Any]], next_cursor: str | None = None
    ) -> dict[str, Any]:
        """One response shape for every answer with cards: ID, search, since or none."""
        answer = {
            "status": status,
            **header,
            "total": total,
            "page_size": page_size,
            "has_more": next_cursor is not None,
            "next_cursor": next_cursor,
            "cards": cards,
        }
        if clamped:
            answer["page_size_clamped_to"] = MAX_PAGE_SIZE
        return answer

    if query.number is not None:
        if (
            query.candidate_id is not None
            or query.search is not None
            or query.since is not None
            or query.undecided
            or query.cursor is not None
        ):
            return {**_refused(NUMBER_WITH_OTHER_CRITERIA), **header}
        number = _number_of(query.number)
        if number is None:
            return {**_refused(NUMBER_INVALID), **header}
        card, retired_number = _find_by_number(snapshot, number)
        if card is None:
            return page_answer(NOT_FOUND, 0, [])
        result = page_answer(OK, 1, [present(card)])
        if retired_number is not None:
            result["redirected_from_number"] = retired_number
        return result

    if query.candidate_id is not None:
        if query.search is not None or query.since is not None or query.undecided or query.cursor is not None:
            return {**_refused(ID_WITH_OTHER_CRITERIA), **header}
        card, redirected_from = _find_by_id(snapshot, query.candidate_id)
        if card is None:
            return page_answer(NOT_FOUND, 0, [])
        result = page_answer(OK, 1, [present(card)])
        if redirected_from:
            result["redirected_from"] = redirected_from
        return result

    words: list[str] = []
    if query.search is not None:
        words = search_words(query.search)
        if not words:
            return {**_refused(SEARCH_HAS_NO_WORDS), **header}
    if query.since is not None and not _is_calendar_date(query.since.strip()):
        return {**_refused(SINCE_INVALID), **header}
    offset = 0
    query_token = _query_token(query)
    snapshot_token = _snapshot_token(snapshot)
    if query.cursor is not None:
        cursor = _decode_cursor(query.cursor)
        if cursor is None or cursor["q"] != query_token:
            return {**_refused(CURSOR_INVALID), **header}
        if cursor["s"] != snapshot_token:
            # The review was rendered again since the first page.
            return {**_refused(CURSOR_STALE), **header}
        offset = cursor["o"]

    since = (query.since or "").strip()
    matches = [
        card
        for card in snapshot["cards"]
        # On or after the marker: a second run on the marker's day adds cards
        # dated that day, so a client sees that day again rather than miss one.
        if (not since or str(card.get("date_added", "")) >= since)
        and (not query.undecided or not card.get("editor_status"))
        and (not words or _matches_words(words, _card_search_words(card)))
    ]
    page = matches[offset : offset + page_size]
    has_more = offset + len(page) < len(matches)
    return page_answer(
        OK,
        len(matches),
        [present(card) for card in page],
        _encode_cursor(offset + len(page), query_token, snapshot_token) if has_more else None,
    )


# Exit codes of the command.
EXIT_REFUSED = 2
EXIT_UNAVAILABLE = 4


def review_cards_command(state_dir: Path, query: CardQuery) -> int:
    """Print the answer to *query* as JSON; 0 for any answer, 2 refused, 4 no snapshot."""
    result = read_cards(state_dir, query)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] == REFUSED:
        return EXIT_REFUSED
    if result["status"] == UNAVAILABLE:
        return EXIT_UNAVAILABLE
    return 0

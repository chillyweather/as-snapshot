"""Find out whether a Russian edition of each undecided book exists (#1181).

The pass mirrors the original-edition completion pass (#968): one pass over
Candidate History, the sources and the model as injected dependencies,
writing learned fields through the shared learned-field envelope, fill-only.
For each selected book:

1. **LiveLib** is searched by the book's lookup title alone (the confirmed
   original title, else the English title, else the title; no subtitle). A
   result is kept when its title is Cyrillic and its author corresponds to
   the book's author (surname and, when both carry one, given name; the
   stored name never vetoes a result). A LiveLib search actually made is
   dated (``russian_edition_livelib_search_date``). LiveLib only locates: its book pages are never fetched,
   and a LiveLib result alone never confirms an edition. LiveLib refuses a
   client after about thirty searches, so a pass makes at most
   :data:`MAX_LIVELIB_SEARCHES` of them, in the order the books come.
2. **The Cyrillic author name** prefers the published spelling: the author
   of the kept LiveLib result, else the stored ``russian_author_name`` when it
   corresponds to the book's author (one that does not is ignored and
   replaced), else
   the Russian label of the author's Wikidata entry (asked only when the
   first two gave nothing); after these, the spellings a model proposed
   (#1300, :class:`AuthorSpellingProposer`). The model is asked once per
   batch, before its lookups, for the batch's first authors written in Latin
   script and not yet asked in the pass, a stored name or not (a stored Wikidata label may be the wrong
   spelling), and is given their Latin names alone; a proposal is used only when
   it is a Cyrillic personal name that corresponds to the book's author
   (:func:`autoscout.russian_edition.accepted_spellings`). Without any name,
   the author route is skipped. A LiveLib or proposed spelling is stored as
   ``russian_author_name`` only when the book ends ``confirmed`` with it (a
   LiveLib one also when it ends ``unconfirmed`` on its own result); a
   Wikidata one whenever it is learned.
3. **The Russian State Library** (by author; when LiveLib located a title,
   by author and that title as well, and both must answer) and 4.
   **LitRes** list the author's Russian-language books by that name; an
   edition is kept when a credited author is both that name and the book's
   author. The distinct spellings are tried in that order, at most
   :data:`MAX_SPELLINGS` per book, until one lists an edition that can pass
   the guards of step 6 (a retelling alone does not stop it). The State
   Library answers ten
   records: an author-only answer with more hits is partial, and settles a
   miss only when LiveLib answered for the book in this pass.
5. **A model** is asked one closed question per book, in batches: which of
   the numbered Russian titles, if any, is the same work. Only editions that
   can pass the guards of step 6 are numbered
   (:class:`SameWorkMatcher`). Its input holds bibliographic fields only
   (:data:`MATCH_ITEM_FIELDS`, :data:`MATCH_ENTRY_FIELDS`), including the
   title's language when known, whether the title is the confirmed original
   (one that is not may itself be a translation) and the listing's language
   as a hint (#1301).
6. :func:`autoscout.russian_edition.decide` applies the guards that do not
   depend on the model and builds the ``russian_edition`` record.

Each source is paced (:func:`request_interval_seconds`, from the Host Policy;
every request goes through the Web Door, which keeps the same pause across
callers and processes), named honestly, and given up for the rest of the pass
after three failures or blocks in a row. LiveLib is optional for
completeness (:meth:`_Lookup.complete`): a book with a Cyrillic author name
from any source, a proposed spelling included, is complete when every enabled
catalogue answered for every spelling tried, and a book without one when
LiveLib and Wikidata, each when enabled, answered for it; either way
at least one edition search (LiveLib, the State Library or LitRes) must have
answered for it, so ``no_find`` always follows a search. A book
that is not complete is recorded only when it is confirmed; otherwise it
gets no record and no lookup date, and is asked again next time. A confirmed
record is never replaced. The pass never reads or writes the editorial
``russian_edition_status`` or the ``russian_edition_verification`` record.
Every book the pass tries gets ``russian_edition_attempt_date``, completed
or not, so a book that could not be completed waits behind the books never
tried. Only what the pass itself set is merged into Candidate History, and
never a lookup or attempt date older than the one there. ``dry_run`` writes
nothing; an interruption recovers by running again. A weekly run found
under the lock immediately before the first write (``weekly_run_check``)
leaves everything unwritten.
"""

from __future__ import annotations

import contextlib
import copy
import http.client
import json
import tempfile
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import field
from datetime import date
from datetime import timedelta
from pathlib import Path
from typing import Any
from typing import Protocol
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.request import Request

from autoscout import elapsed_time
from autoscout.host_policy import committed_policy
from autoscout.json_io import read_json
from autoscout.json_io import read_json_or_default
from autoscout.learned_field_completion import SCOPE_CURRENT
from autoscout.learned_field_completion import SCOPE_UNDECIDED
from autoscout.learned_field_completion import LearnedFieldSpec
from autoscout.learned_field_completion import history_match
from autoscout.learned_field_completion import load_aliases
from autoscout.learned_field_completion import persist_learned_fields
from autoscout.learned_field_completion import project_fields
from autoscout.learned_field_completion import read_history
from autoscout.learned_field_completion import seal_finalization
from autoscout.learned_field_completion import select_records
from autoscout.model_client import ModelCallStatus
from autoscout.model_client import ModelRequest
from autoscout.model_client import description_model_client
from autoscout.russian_edition import ATTEMPT_DATE_FIELD
from autoscout.russian_edition import AUTHOR_NAME_FIELD
from autoscout.russian_edition import LEARNED_FIELDS
from autoscout.russian_edition import LIVELIB_SEARCH_DATE_FIELD
from autoscout.russian_edition import LOOKUP_DATE_FIELD
from autoscout.russian_edition import MATCH_RESPONSE_SCHEMA
from autoscout.russian_edition import MAX_PROPOSED_SPELLINGS
from autoscout.russian_edition import RUSSIAN_EDITION_FIELD
from autoscout.russian_edition import SPELLING_RESPONSE_SCHEMA
from autoscout.russian_edition import STATUS_CONFIRMED
from autoscout.russian_edition import STATUS_UNCONFIRMED
from autoscout.russian_edition import TitleGroup
from autoscout.russian_edition import accepted_spellings
from autoscout.russian_edition import build_no_find
from autoscout.russian_edition import credits_author
from autoscout.russian_edition import cyrillic_name
from autoscout.russian_edition import decide
from autoscout.russian_edition import eligible_titles
from autoscout.russian_edition import is_confirmed
from autoscout.russian_edition import is_retelling
from autoscout.russian_edition import model_entry
from autoscout.russian_edition import names_correspond
from autoscout.russian_edition import russian_main_title
from autoscout.russian_edition import validate_match_response
from autoscout.russian_edition import validate_russian_edition
from autoscout.russian_edition import validate_spelling_response
from autoscout.russian_edition import wikidata_russian_name
from autoscout.russian_edition import written_in
from autoscout.russian_edition_settings import WeeklySettings
from autoscout.russian_edition_settings import weekly_settings
from autoscout.russian_edition_sources import CATALOGUE_SOURCES
from autoscout.russian_edition_sources import LITRES_SEARCH_URL
from autoscout.russian_edition_sources import LIVELIB_ROOT
from autoscout.russian_edition_sources import SOURCE_LITRES
from autoscout.russian_edition_sources import SOURCE_LIVELIB
from autoscout.russian_edition_sources import SOURCE_RSL
from autoscout.russian_edition_sources import SOURCE_WIKIDATA
from autoscout.russian_edition_sources import SOURCES
from autoscout.russian_edition_sources import WIKIDATA_API_URL
from autoscout.russian_edition_sources import EditionEntry
from autoscout.russian_edition_sources import LiveLibResult
from autoscout.russian_edition_sources import has_cyrillic
from autoscout.russian_edition_sources import is_block_page
from autoscout.russian_edition_sources import litres_art_url
from autoscout.russian_edition_sources import litres_search_url
from autoscout.russian_edition_sources import livelib_search_url
from autoscout.russian_edition_sources import parse_litres_art
from autoscout.russian_edition_sources import parse_litres_search
from autoscout.russian_edition_sources import parse_livelib_search
from autoscout.russian_edition_sources import parse_rsl_author_answer
from autoscout.russian_edition_sources import parse_wikidata_search
from autoscout.russian_edition_sources import rsl_author_query
from autoscout.russian_edition_sources import wikidata_search_url
from autoscout.source_language import is_english_language
from autoscout.state_store import StateStore
from autoscout.state_store import open_state_store
from autoscout.title_evidence import TITLE_TYPE_ORIGINAL
from autoscout.work_age import BASIS_ORIGINAL_EDITION

STAGE_NAME = "russian-edition-completion"
REPORT_FILENAME = "russian-edition-completion.json"
_SEAL_PENDING_FILENAME = ".russian-edition-completion-seal-pending.json"

# The name every request carries, so a site owner can see who is asking.
CLIENT_NAME = "AutoScout Russian-edition check"
# A book without a confirmed edition is asked again after four weeks, as the
# original-edition pass does: translations keep appearing.
RETRY_AFTER_DAYS = 28
# Wikidata's spacing makes 150 books take more than 15 minutes.
STAGE_BUDGET_SECONDS = 30 * 60.0
MAX_BOOKS = 150
# A source that failed or blocked this many times in a row is not asked
# again in the same pass.
SOURCE_FAILURE_LIMIT = 3
# Where each source is asked: the URL its Host Policy entry is found by (#1394).
SOURCE_URLS = {
    SOURCE_LIVELIB: LIVELIB_ROOT,
    SOURCE_WIKIDATA: WIKIDATA_API_URL,
    SOURCE_RSL: "https://search.rsl.ru/",
    SOURCE_LITRES: LITRES_SEARCH_URL,
}
# LiveLib answered 31 searches 3 seconds apart and then sent every search to
# its rate-limit captcha for longer than ten minutes (2026-11-21), so a pass
# stays well below that. A repeat of a search already answered is not counted.
MAX_LIVELIB_SEARCHES = 25
REQUEST_TIMEOUT_SECONDS = 20.0
MAX_RESPONSE_BYTES = 2_000_000
MATCH_BATCH_SIZE = 10
MATCH_CALL_TIMEOUT_SECONDS = 120.0
MATCH_RETRIES = 1
MIN_MATCH_SECONDS = 30.0
# Inside the weekly run the stage starts only with this much time left: one
# request and one model call.
MIN_STAGE_SECONDS = REQUEST_TIMEOUT_SECONDS + MIN_MATCH_SECONDS
# While a model call runs, the stage's progress snapshot is refreshed this
# often (real seconds), so the doctor never reads a live stage as stalled.
KEEPALIVE_TICK_SECONDS = 0.25
DESCRIPTION_LIMIT = 400
# A book's catalogues are asked under at most this many distinct spellings.
MAX_SPELLINGS = 3
# The spelling call (#1300) is one per batch and short; below the floor it is skipped.
SPELLING_CALL_TIMEOUT_SECONDS = 90.0
MIN_SPELLING_SECONDS = 30.0
# What the spelling call always leaves the batch. A book can need several
# catalogue requests (the State Library twice per spelling, LitRes, up to
# three spellings) before the match call, and the spelling call is only a
# help: it yields to that ordinary work whenever time is short.
SPELLING_RESERVE_SECONDS = 180.0

# Everything the model is given, field by field. Nothing editorial (editor
# status, note, priority, visibility, taste profile, risk) is ever added.
MATCH_ITEM_FIELDS = (
    "candidate_id",
    "title",
    "subtitle",
    "title_language",
    "title_is_confirmed_original",
    "listing_language",
    "author",
    "first_published_year",
    "description",
    "russian_titles",
)
MATCH_ENTRY_FIELDS = ("number", "title", "publisher", "year", "sources")

MATCH_PROMPT = (
    "Read items.json. Each item is one book (title, subtitle, title_language, title_is_confirmed_original, "
    "listing_language, author, first_published_year, description) "
    "and a numbered list of Russian-language titles that Russian catalogues and bookshops list for its author.\n"
    "For each book, answer the number of the Russian title that is an edition of this same work: a "
    "Russian translation of the whole book, under whatever Russian title it was published.\n"
    "When title_is_confirmed_original is false, the title may itself be a translation (into title_language, "
    "when known) of an original in a third language. Russian titles are often not literal translations: "
    "judge whether one is this work from the author, the description and what you know of the author's books. "
    "listing_language is the language of the list the book was found on: a hint, not the title's language.\n"
    "Answer null when none of them is. Another book by the same author, a summary, abridgement, "
    "'key ideas' retelling or workbook of the book, and a book about the author are not the same work.\n"
    "When several numbers are the same work, prefer one whose sources include rsl or litres.\n"
    "Never guess: answer null when unsure.\n"
    "Return one entry per candidate_id, echoing the exact candidate_id from the item.\n"
)
SPELLING_PROMPT = (
    "Read authors.json: a list of authors' names in Latin script.\n"
    f"For each author, give up to {MAX_PROPOSED_SPELLINGS} conventional Russian spellings of the name, as Russian "
    "publishers and library catalogues print it on translated books, given name first and surname last "
    "(for example: Дэвид Маколи). Give the most usual spelling first.\n"
    "When the name has never been printed in Russian, give its usual Russian transliteration.\n"
    "Give the name alone, without dates, commas or notes.\n"
    "Return one entry per author, echoing the exact name from the list.\n"
)
SPELLING_AUTHORS_FILENAME = "authors.json"
MATCH_ITEMS_FILENAME = "items.json"
MATCH_SCHEMA_FILENAME = "response-schema.json"
MATCH_RESPONSE_FILENAME = "response.json"

OUTCOME_ANSWERED = "answered"
OUTCOME_BLOCKED = "blocked"
OUTCOME_FAILED = "failed"

RESULT_COUNTS = (
    "considered",
    "skipped_decided",
    "skipped_settled",
    "over_ceiling",
    "confirmed",
    "unconfirmed",
    "no_find",
    "not_completed",
    "match_unavailable",
    "budget_exhausted",
    "author_name_learned",
    "author_spellings_proposed",
    "author_spellings_rejected",
    "author_spelling_unavailable",
    "found_by_proposed_spelling",
)


@dataclass(frozen=True)
class SourceAnswer:
    """What one request got: ``answered`` with a body, ``blocked`` or ``failed``.

    ``sent`` is false for a failure with nothing sent to the source (#1394):
    the Web Door refused the request, or its wait did not fit in the timeout.
    """

    outcome: str
    body: str = ""
    sent: bool = True


class SourceFetcher(Protocol):
    def fetch(self, source: str, target: str, *, timeout: float) -> SourceAnswer: ...


class SameWorkMatcher(Protocol):
    def match(self, items: Sequence[Mapping[str, Any]], *, timeout: float) -> dict[str, int | None] | None: ...


class AuthorSpellingProposer(Protocol):
    """Proposes Russian spellings for Latin author names: author → spellings, or ``None`` without an answer."""

    def propose(self, authors: Sequence[str], *, timeout: float) -> dict[str, list[str]] | None: ...


class _BudgetExhausted(Exception):
    """The stage deadline passed before the next request."""


class _SourceUnavailable(Exception):
    """The source did not answer usably, or was given up for this pass."""


class _WeeklyRunStarted(Exception):
    """A weekly run started while the sources were asked; nothing is written."""


WEEKLY_RUN_IN_PROGRESS = "weekly_run_in_progress"
# The weekly stage's limits in the weekly config are not usable.
INVALID_WEEKLY_CONFIG = "invalid_weekly_config"


def _guarded_lock(
    publish_lock: Callable[[], Any] | None, weekly_run_check: Callable[[], bool] | None
) -> Callable[[], Any] | None:
    """``publish_lock`` that, once taken, refuses to go on when a weekly run is in progress.

    The command checks the weekly run when it starts; the lookups can take
    half an hour, so the check is made again under the lock, immediately
    before anything is written. A refusal leaves the lock normally before it
    is signalled: nothing was written, and a report transaction left by an
    exception keeps its marker as a half-written report.
    """
    if weekly_run_check is None:
        return publish_lock

    @contextlib.contextmanager
    def lock() -> Any:
        held = contextlib.ExitStack()
        if publish_lock is not None:
            held.enter_context(publish_lock())
        try:
            refused = weekly_run_check()
        except BaseException:
            held.close()
            raise
        if refused:
            held.close()
            raise _WeeklyRunStarted
        with held:
            yield

    return lock


@dataclass
class CompletionReport:
    considered: int = 0
    skipped_decided: int = 0
    skipped_settled: int = 0
    over_ceiling: int = 0
    confirmed: int = 0
    unconfirmed: int = 0
    no_find: int = 0
    # Sources could not all answer, or the model gave no answer for the book.
    not_completed: int = 0
    match_unavailable: int = 0
    budget_exhausted: int = 0
    author_name_learned: int = 0
    # Model-proposed author spellings (#1300): accepted and refused by the
    # name guard, spelling calls without a usable answer, and books confirmed
    # with a proposed spelling as the author name.
    author_spellings_proposed: int = 0
    author_spellings_rejected: int = 0
    author_spelling_unavailable: int = 0
    found_by_proposed_spelling: int = 0
    # Source → answered, blocked and failed requests, and requests not made
    # because the source was given up or its ceiling was reached.
    sources: dict[str, dict[str, int]] = field(
        default_factory=lambda: {
            source: {"answered": 0, "blocked": 0, "failed": 0, "not_asked": 0} for source in SOURCES
        }
    )
    # Identity key → the learned fields this pass set on that record, and
    # their values: the only values merged into Candidate History.
    learned: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def touched(self) -> set[str]:
        return set(self.learned)

    def learn(self, record: dict[str, Any], name: str, value: Any) -> None:
        """Set one learned field on ``record`` and remember that this pass set it."""
        record[name] = copy.deepcopy(value)
        self.learned.setdefault(str(record.get("identity_key", "")), {})[name] = copy.deepcopy(value)

    def as_dict(self) -> dict[str, Any]:
        counts: dict[str, Any] = {name: int(getattr(self, name)) for name in RESULT_COUNTS}
        counts["sources"] = {source: dict(values) for source, values in self.sources.items()}
        return counts


# ── Selection ────────────────────────────────────────────────────────────


def request_interval_seconds(source: str) -> float:
    """The pause between two requests of the pass to *source*: its Host Policy entry's delay (#1394).

    LiveLib's 6 seconds, Wikidata's 7 and LitRes's 1 are stated in the Host
    Policy only. The State Library's entry asks none; its lookups declare
    their own second to the Web Door
    (:data:`autoscout.russian_editions.RSL_LOOKUP_DELAY_SECONDS`), which the
    pass keeps too. The Web Door keeps the same pause again, from the end of
    the previous request to the entry, whoever sent it.
    """
    from autoscout.russian_editions import RSL_LOOKUP_DELAY_SECONDS

    entry = committed_policy().entry_for_url(SOURCE_URLS[source])
    declared = RSL_LOOKUP_DELAY_SECONDS if source == SOURCE_RSL else 0.0
    return max(entry.min_delay_seconds if entry is not None else 0.0, declared)


def _date_field(record: Mapping[str, Any], name: str) -> date | None:
    try:
        return date.fromisoformat(str(record.get(name, "")))
    except ValueError:
        return None


def _lookup_date(record: Mapping[str, Any]) -> date | None:
    return _date_field(record, LOOKUP_DATE_FIELD)


def _attempt_date(record: Mapping[str, Any]) -> date | None:
    """The last attempt; a record looked up before attempts were recorded counts its lookup."""
    return _date_field(record, ATTEMPT_DATE_FIELD) or _lookup_date(record)


def _is_settled(record: Mapping[str, Any], today: date) -> bool:
    """True when the record holds a confirmed edition or was looked up within the retry interval."""
    if is_confirmed(record.get(RUSSIAN_EDITION_FIELD)):
        return True
    looked_up = _lookup_date(record)
    return looked_up is not None and today - looked_up < timedelta(days=RETRY_AFTER_DAYS)


def _decided(record: Mapping[str, Any]) -> bool:
    return bool(str(record.get("editor_status", "") or "").strip())


def order_records(
    records: Sequence[dict[str, Any]],
    current: Sequence[Any],
    history: Sequence[dict[str, Any]],
    aliases: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Books of the current candidate snapshot first, then the rest.

    Within each: never-attempted books first; then, among attempted books,
    those never searched on LiveLib, then the oldest LiveLib search, then
    the oldest attempt.
    """
    in_current = [
        matched
        for row in current
        if isinstance(row, Mapping) and (matched := history_match(row, history, aliases)) is not None
    ]

    def rank(indexed: tuple[int, dict[str, Any]]) -> tuple[int, int, int, str, str, int]:
        index, record = indexed
        attempted = _attempt_date(record)
        searched = _date_field(record, LIVELIB_SEARCH_DATE_FIELD)
        current_rank = 0 if any(record is matched for matched in in_current) else 1
        return (
            current_rank,
            0 if attempted is None else 1,
            0 if searched is None else 1,
            searched.isoformat() if searched else "",
            attempted.isoformat() if attempted else "",
            index,
        )

    return [record for _, record in sorted(enumerate(records), key=rank)]


# ── The book ─────────────────────────────────────────────────────────────


def _first_author(record: Mapping[str, Any]) -> str:
    authors = record.get("primary_authors")
    if isinstance(authors, list):
        return str(next((author for author in authors if str(author).strip()), "") or "").strip()
    return str(authors or "").strip()


def stored_author_name(record: Mapping[str, Any], author: str | None = None) -> str:
    """The stored ``russian_author_name`` when it is the book's author, else empty.

    A stored name that does not correspond to the book's Latin ``author``
    (by default the record's first author) — a stale «Джон Грин» on a Robert
    Greene record — is ignored, as if absent.
    """
    name = cyrillic_name(record.get(AUTHOR_NAME_FIELD))
    latin = _first_author(record) if author is None else author
    return name if name and latin and names_correspond(name, latin) else ""


def _split_title(title: str) -> tuple[str, str]:
    for separator in (":", "：", " — ", " – ", " - "):
        if separator in title:
            head, tail = title.split(separator, 1)
            if head.strip():
                return head.strip(), tail.strip()
    return title.strip(), ""


def _language(value: Any) -> str | None:
    return str(value or "").strip().casefold() or None


def _source_language(record: Mapping[str, Any]) -> str | None:
    """The language of the source that listed the book, else the one language all its sources share."""
    signal = record.get("primary_signal")
    language = _language(signal.get("language")) if isinstance(signal, Mapping) else None
    if language:
        return language
    evidence = record.get("source_evidence")
    entries = evidence if isinstance(evidence, list) else []
    languages = {_language(entry.get("language")) for entry in entries if isinstance(entry, Mapping)}
    return languages.pop() if len(languages) == 1 else None


def _lookup_title_source(record: Mapping[str, Any]) -> tuple[str, str | None, bool]:
    """The full lookup title, its language when known, and whether it is the confirmed original title.

    The language is known for the confirmed original when its language is
    confirmed, and for the English title, except when that is the listed title
    copied as it reads (``english_title_type`` ``original``) on a list known not
    to be English («Corona Nostra» on a Spanish list). The listing's language is
    not the title's (an English memoir on a French list), so the book's own
    title has none.
    """
    edition = record.get("original_edition")
    if isinstance(edition, Mapping) and edition.get("status") == STATUS_CONFIRMED:
        original = str(edition.get("original_title", "") or "").strip()
        if original:
            language = (
                _language(edition.get("original_language")) if edition.get("language_confirmed") is True else None
            )
            return original, language, True
    english = str(record.get("english_title", "") or "").strip()
    if english:
        listing = _source_language(record)
        copied = (
            record.get("english_title_type") == TITLE_TYPE_ORIGINAL and listing and not is_english_language(listing)
        )
        return english, None if copied else "en", False
    return str(record.get("title", "") or "").strip(), None, False


def _full_lookup_title(record: Mapping[str, Any]) -> str:
    return _lookup_title_source(record)[0]


def lookup_title(record: Mapping[str, Any]) -> str:
    """The original title when confirmed, else the English title, else the title; without the subtitle."""
    return _split_title(_full_lookup_title(record))[0]


def _has_english_evidence(record: Mapping[str, Any]) -> bool:
    """True when the primary signal or any source evidence entry is from an English source."""
    evidence = record.get("source_evidence")
    entries = [record.get("primary_signal"), *(evidence if isinstance(evidence, list) else [])]
    return any(isinstance(entry, Mapping) and is_english_language(entry.get("language") or "") for entry in entries)


def _translation_age(record: Mapping[str, Any], work_age: Mapping[str, Any]) -> bool:
    """True when the work age was looked up by the book's own title or ISBN, on a listing known not to be English.

    The listing's language stands for the title's, except when an English
    source listed the book too: then it was also listed under its English title,
    and the year is the English work's (an English book on a French list keeps
    its year). Otherwise an original listed in its own non-English language
    loses its year too, since the record cannot tell it from a translation; the
    model and the editor are the guard there.
    """
    if work_age.get("basis") == BASIS_ORIGINAL_EDITION or _has_english_evidence(record):
        return False
    language = _source_language(record)
    return language is not None and not is_english_language(language)


def first_published_year(record: Mapping[str, Any]) -> int | None:
    """The work's first publication year: the work-age record, else the confirmed original edition.

    A book listed in a language known not to be English and looked up by its
    own title or ISBN carries the translation's age, not the work's (Perry's
    German edition, 2021, after the Russian one of 2020), so that work-age year
    is not used (#1301). A year looked up by the confirmed original edition, or
    for a book listed in English or in an unknown language, or listed by an
    English source too, is used.
    """
    work_age = record.get("work_age")
    if isinstance(work_age, Mapping) and work_age.get("status") == "found" and not _translation_age(record, work_age):
        year = work_age.get("first_publish_year")
        if isinstance(year, int) and not isinstance(year, bool):
            return year
    edition = record.get("original_edition")
    if isinstance(edition, Mapping) and edition.get("status") == STATUS_CONFIRMED:
        year = edition.get("original_first_published_year")
        if isinstance(year, int) and not isinstance(year, bool):
            return year
    return None


def _description(record: Mapping[str, Any]) -> str:
    for key in ("content_description", "english_annotation", "short_description"):
        value = " ".join(str(record.get(key, "") or "").split())
        if value:
            return value[:DESCRIPTION_LIMIT]
    return ""


def _candidate_id(record: Mapping[str, Any]) -> str:
    return str(record.get("candidate_id") or record.get("identity_key", ""))


def match_item(record: Mapping[str, Any], groups: Sequence[TitleGroup]) -> dict[str, Any]:
    """One book for the model: :data:`MATCH_ITEM_FIELDS` and nothing else."""
    full_title, title_language, confirmed_original = _lookup_title_source(record)
    title, subtitle = _split_title(full_title)
    return {
        "candidate_id": _candidate_id(record),
        "title": title,
        "subtitle": subtitle,
        "title_language": title_language,
        "title_is_confirmed_original": confirmed_original,
        "listing_language": _source_language(record),
        "author": _first_author(record),
        "first_published_year": first_published_year(record),
        "description": _description(record),
        "russian_titles": [model_entry(number, group) for number, group in enumerate(groups, start=1)],
    }


# ── Sources ──────────────────────────────────────────────────────────────


class _Sources:
    """Requests of one pass: pacing, the per-source failure limit, a cache and the counts."""

    def __init__(
        self,
        fetcher: SourceFetcher,
        enabled: Sequence[str],
        report: CompletionReport,
        deadline: float,
        monotonic: Callable[[], float],
        sleeper: Callable[[float], None],
        today: date,
        ceilings: Mapping[str, int] | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._ceilings = dict(ceilings or {})
        self._made: dict[str, int] = {}
        self.today = today.isoformat()
        self.enabled = frozenset(enabled)
        self.report = report
        self._deadline = deadline
        self._monotonic = monotonic
        self._sleeper = sleeper
        self._failures: dict[str, int] = {}
        self._last_request: dict[str, float] = {}
        self._intervals = {source: request_interval_seconds(source) for source in SOURCES}
        self._cache: dict[tuple[str, str], Any] = {}

    def usable(self, source: str) -> bool:
        return source in self.enabled

    def made(self, source: str) -> int:
        """How many requests were actually sent to ``source`` in this pass."""
        return self._made.get(source, 0)

    def _pace(self, source: str) -> None:
        """Wait the source's pause since its previous request ended, as the Web Door counts it (#1394).

        So in a pass alone on the machine the door has nothing more to wait,
        and the request keeps its whole timeout.
        """
        last = self._last_request.get(source)
        now = self._monotonic()
        if last is not None:
            wait = last + self._intervals[source] - now
            if wait > 0:
                if now + wait >= self._deadline:
                    raise _BudgetExhausted
                self._sleeper(wait)

    def ask(self, source: str, target: str, parse: Callable[[str], Any]) -> Any:
        """The parsed answer of ``source`` for ``target``; raise when it gives none."""
        key = (source, target)
        if key in self._cache:
            return self._cache[key]
        counts = self.report.sources[source]
        given_up = self._failures.get(source, 0) >= SOURCE_FAILURE_LIMIT
        ceiling = self._ceilings.get(source)
        if given_up or (ceiling is not None and self._made.get(source, 0) >= ceiling):
            counts["not_asked"] += 1
            raise _SourceUnavailable
        if self._monotonic() >= self._deadline:
            raise _BudgetExhausted
        self._pace(source)
        remaining = self._deadline - self._monotonic()
        if remaining <= 0:
            raise _BudgetExhausted
        answer = self._fetcher.fetch(source, target, timeout=min(REQUEST_TIMEOUT_SECONDS, remaining))
        if answer.sent:
            # A request that went out counts and is paced from its end; one with nothing sent does neither.
            self._made[source] = self._made.get(source, 0) + 1
            self._last_request[source] = self._monotonic()
        parsed = parse(answer.body) if answer.outcome == OUTCOME_ANSWERED else None
        if parsed is not None:
            counts["answered"] += 1
            self._failures[source] = 0
            self._cache[key] = parsed
            return parsed
        blocked = answer.outcome == OUTCOME_BLOCKED or (
            answer.outcome == OUTCOME_ANSWERED and is_block_page(answer.body)
        )
        counts["blocked" if blocked else "failed"] += 1
        self._failures[source] = self._failures.get(source, 0) + 1
        raise _SourceUnavailable


@dataclass
class _Lookup:
    """What the sources gave for one book.

    ``unanswered`` names the sources that were needed and gave nothing,
    ``searched`` the edition searches (LiveLib, the catalogues) that answered.
    ``wikidata_name`` is the name Wikidata gave, ``published_name`` LiveLib's;
    ``proposed_found`` is true when the editions were found under a
    model-proposed spelling that no other source gave; the book counts in
    ``found_by_proposed_spelling`` only when it then ends ``confirmed``.
    ``partial`` names the catalogues whose author-only answer was partial
    (more hits than records read).
    """

    record: dict[str, Any]
    author_name: str = ""
    wikidata_name: str = ""
    published_name: str = ""
    proposed_found: bool = False
    groups: list[TitleGroup] = field(default_factory=list)
    unanswered: set[str] = field(default_factory=set)
    searched: set[str] = field(default_factory=set)
    partial: set[str] = field(default_factory=set)

    @property
    def complete(self) -> bool:
        """True when what is known about the book does not depend on a source that did not answer.

        At least one edition search must have answered. With a Cyrillic
        author name from any source (a model-proposed spelling included),
        every enabled catalogue must have answered for every spelling tried;
        LiveLib and Wikidata no longer matter, so a true absence under a
        proposed spelling is a ``no_find``. Without a name, LiveLib and
        Wikidata, each when enabled, must have answered. A partial
        author-only State Library answer counts as an answer only when
        LiveLib answered for the book in this pass; otherwise the book stays
        open (it never stops a confirmed edition, which needs no completeness).
        """
        unanswered = set(self.unanswered)
        if SOURCE_LIVELIB not in self.searched:
            unanswered |= self.partial
        if not self.searched or unanswered & set(CATALOGUE_SOURCES):
            return False
        return bool(self.author_name) or not self.unanswered & {SOURCE_LIVELIB, SOURCE_WIKIDATA}


def _kept_livelib(results: Sequence[LiveLibResult], author: str) -> LiveLibResult | None:
    """The first result with a Cyrillic title whose author corresponds to the book's author; a retelling only when nothing else is.

    Correspondence is decided against the book's own (Latin) author, never
    against a stored Cyrillic name, so a wrong stored name cannot veto it.
    """
    kept = [
        result
        for result in results
        if has_cyrillic(result.title) and result.author and names_correspond(result.author, author)
    ]
    plain = [result for result in kept if not is_retelling(_livelib_entry(result))]
    chosen = plain or kept
    return chosen[0] if chosen else None


def _livelib_entry(result: LiveLibResult) -> EditionEntry:
    return EditionEntry(
        source=SOURCE_LIVELIB,
        title=result.title,
        authors=(result.author,),
        language="ru" if has_cyrillic(result.title) else "",
        url=result.url,
    )


def _wikidata_name(sources: _Sources, author: str) -> str:
    """The author's Russian label from one Wikidata search answered in Russian."""
    hits = sources.ask(SOURCE_WIKIDATA, wikidata_search_url(author), parse_wikidata_search)
    return wikidata_russian_name(hits, author)


def _catalogue_queries(sources: _Sources, name: str, title: str) -> list[tuple[str, str, Callable[[str], Any]]]:
    """The catalogue requests for one spelling: (source, target, parser).

    The State Library answers only its first ten records, so with a located
    Russian ``title`` it is asked by author and title; and, since the
    located title is not known to be the same work, by author alone too.
    """
    queries = [rsl_author_query(name, title), rsl_author_query(name)] if title else [rsl_author_query(name)]

    def rsl_parser(query: str) -> Callable[[str], Any]:
        return lambda body: parse_rsl_author_answer(body, query, sources.today)

    requests: list[tuple[str, str, Callable[[str], Any]]] = [
        (SOURCE_RSL, query, rsl_parser(query)) for query in queries
    ]
    requests.append((SOURCE_LITRES, litres_search_url(name), parse_litres_search))
    return [request for request in requests if sources.usable(request[0])]


def _partial_author_answer(source: str, target: str, listed: Any) -> bool:
    """True for a State Library answer by author alone that was partial; a title-scoped answer never is."""
    return source == SOURCE_RSL and " AND title:(" not in target and bool(getattr(listed, "partial", False))


def _catalogue_entries(sources: _Sources, lookup: _Lookup, name: str, title: str) -> list[EditionEntry]:
    """The author's Russian-language editions in the State Library and on LitRes, by ``name``.

    A catalogue counts as answered for the book only when every request to
    it answered; a partial author-only State Library answer is noted
    (:attr:`_Lookup.partial`). An edition is kept when it is in Russian and a
    credited author is both ``name`` and the book's own author.
    """
    latin = _first_author(lookup.record)
    entries: list[EditionEntry] = []
    seen: set[tuple[str, str]] = set()
    failed: set[str] = set()
    requests = _catalogue_queries(sources, name, title)
    for source, target, parse in requests:
        try:
            listed = sources.ask(source, target, parse)
        except _SourceUnavailable:
            failed.add(source)
            continue
        if _partial_author_answer(source, target, listed):
            lookup.partial.add(source)
        for entry in listed:
            key = (entry.source, entry.url)
            if key not in seen and entry.language == "ru" and credits_author(entry, name, latin):
                seen.add(key)
                entries.append(entry)
    asked = {request[0] for request in requests}
    lookup.unanswered |= failed
    lookup.searched |= asked - failed
    return entries


def _spelling_key(name: str) -> str:
    return " ".join(name.casefold().replace("ё", "е").split())


def _spellings(*names: str) -> list[str]:
    """The distinct non-empty spellings, in order, at most :data:`MAX_SPELLINGS`."""
    distinct: dict[str, str] = {}
    for name in names:
        if name:
            distinct.setdefault(_spelling_key(name), name)
    return list(distinct.values())[:MAX_SPELLINGS]


def _locate(record: Mapping[str, Any], sources: _Sources, lookup: _Lookup) -> LiveLibResult | None:
    title = lookup_title(record)
    if not sources.usable(SOURCE_LIVELIB) or not title:
        return None
    before = sources.made(SOURCE_LIVELIB)
    try:
        results = sources.ask(SOURCE_LIVELIB, livelib_search_url(title), parse_livelib_search)
    except _SourceUnavailable:
        lookup.unanswered.add(SOURCE_LIVELIB)
        return None
    finally:
        if sources.made(SOURCE_LIVELIB) > before:
            # A search was sent for this book, whatever came back.
            sources.report.learn(lookup.record, LIVELIB_SEARCH_DATE_FIELD, sources.today)
    lookup.searched.add(SOURCE_LIVELIB)
    return _kept_livelib(results, _first_author(record))


def look_up(record: dict[str, Any], sources: _Sources, proposed: Sequence[str] = ()) -> _Lookup:
    """Ask the sources about one book; :class:`_BudgetExhausted` stops it.

    ``proposed`` holds the accepted model-proposed spellings of the book's
    author, tried after the LiveLib, stored and Wikidata ones.

    The spellings are tried in order until one lists a catalogue edition that
    can pass the guards (:func:`eligible_titles`): a spelling that lists only
    a retelling, or an edition dated before the work, does not stop the
    search. The spelling that stopped it is the author name, and the model
    sees its eligible titles with the LiveLib result. When none stops it, the
    author name is the first spelling and the model sees the LiveLib result
    alone, if any.
    """
    lookup = _Lookup(record=record)
    author = _first_author(record)
    stored = stored_author_name(record)
    located = _locate(record, sources, lookup)
    published = cyrillic_name(located.author) if located is not None else ""
    lookup.published_name = published
    if not published and not stored and sources.usable(SOURCE_WIKIDATA) and author:
        try:
            lookup.wikidata_name = _wikidata_name(sources, author)
        except _SourceUnavailable:
            lookup.unanswered.add(SOURCE_WIKIDATA)
    known = {_spelling_key(name) for name in (published, stored, lookup.wikidata_name) if name}
    names = _spellings(published, stored, lookup.wikidata_name, *proposed)
    russian_title = russian_main_title(located.title) if located is not None else ""
    livelib = [_livelib_entry(located)] if located is not None else []

    def listed(entries: Sequence[EditionEntry], name: str) -> list[TitleGroup]:
        # Only editions that can pass the guards are numbered: the model never
        # picks one the guards would then reject while an eligible one is listed.
        return eligible_titles(
            [*entries, *livelib], author_name=name, latin_author=author, first_year=first_published_year(record)
        )

    for name in names:
        groups = listed(_catalogue_entries(sources, lookup, name, russian_title), name)
        if any(entry.source in CATALOGUE_SOURCES for group in groups for entry in group.entries):
            lookup.author_name, lookup.groups = name, groups
            lookup.proposed_found = _spelling_key(name) not in known
            return lookup
    lookup.author_name = names[0] if names else ""
    lookup.groups = listed([], lookup.author_name)
    return lookup


# ── The pass ─────────────────────────────────────────────────────────────


def _propose_spellings(
    proposer: AuthorSpellingProposer | None,
    chunk: Sequence[Mapping[str, Any]],
    proposals: dict[str, list[str]],
    *,
    deadline: float,
    monotonic: Callable[[], float],
    report: CompletionReport,
) -> None:
    """Ask once for the chunk's distinct first authors in Latin script not yet asked in this pass.

    An author with a stored name is asked too: on a book still open that name
    was never confirmed by a catalogue (a Wikidata label, say), and it is
    tried first anyway.

    Only the Latin names go to ``proposer``; a name in another script is
    never sent. The call always leaves :data:`SPELLING_RESERVE_SECONDS` of
    the budget for the batch's lookups and match: it is started only with at
    least :data:`MIN_SPELLING_SECONDS` beyond that reserve, and its timeout
    is clamped so the reserve stays. Each
    asked author gets the accepted spellings in ``proposals``, possibly none;
    no answer, an exception or a malformed answer leaves every one of them
    without a proposal, and the pass goes on as without a proposer.
    """
    authors = list(
        dict.fromkeys(
            author
            for record in chunk
            if (author := _first_author(record)) and author not in proposals and written_in(author, "LATIN")
        )
    )
    if proposer is None or not authors:
        return
    available = deadline - monotonic() - SPELLING_RESERVE_SECONDS
    if available < MIN_SPELLING_SECONDS:
        return
    for author in authors:
        proposals[author] = []
    try:
        answer = proposer.propose(authors, timeout=min(SPELLING_CALL_TIMEOUT_SECONDS, available))
    except Exception:
        # A proposal is a help, never a condition: no failure of it stops the pass.
        answer = None
    # An answer that names none of the authors asked (empty, or every name
    # changed) is no answer; an empty list for an author echoed is one.
    if not isinstance(answer, Mapping) or not any(author in answer for author in authors):
        report.author_spelling_unavailable += 1
        return
    for author in authors:
        given = answer.get(author)
        values = given if isinstance(given, list) else []
        offered = [value for value in values if isinstance(value, str) and value.strip()][:MAX_PROPOSED_SPELLINGS]
        accepted = accepted_spellings(offered, author)
        proposals[author] = accepted
        report.author_spellings_proposed += len(accepted)
        report.author_spellings_rejected += sum(1 for value in offered if not accepted_spellings([value], author))


def _ask_matcher(
    matcher: SameWorkMatcher, items: Sequence[Mapping[str, Any]], deadline: float, monotonic: Callable[[], float]
) -> Any:
    """One match call and its retry, each clamped to the budget left and never started below the floor."""
    answer = matcher.match(items, timeout=min(MATCH_CALL_TIMEOUT_SECONDS, deadline - monotonic()))
    for _ in range(MATCH_RETRIES):
        remaining = deadline - monotonic()
        if isinstance(answer, Mapping) or remaining < MIN_MATCH_SECONDS:
            break
        answer = matcher.match(items, timeout=min(MATCH_CALL_TIMEOUT_SECONDS, remaining))
    return answer


def _mark_attempt(record: dict[str, Any], today: date, report: CompletionReport) -> None:
    """Date the attempt on a book, completed or not: it orders the queue and never settles the book."""
    report.learn(record, ATTEMPT_DATE_FIELD, today.isoformat())


def _name_to_store(lookup: _Lookup, edition: Mapping[str, Any] | None) -> str:
    """The Cyrillic name this book teaches, or empty.

    A Wikidata name is kept whenever it was learned. A LiveLib or
    model-proposed spelling is kept only when the book ends ``confirmed``
    with it as the author name; a LiveLib one also when the book ends
    ``unconfirmed`` on the LiveLib result it came from.
    """
    status = edition["status"] if edition is not None else None
    if status == STATUS_CONFIRMED:
        return lookup.author_name
    if status == STATUS_UNCONFIRMED:
        return cyrillic_name(edition["russian_author"]) if edition is not None else ""
    return lookup.wikidata_name


def _store(lookup: _Lookup, edition: Mapping[str, Any] | None, today: date, report: CompletionReport) -> None:
    """Write what one book learned onto its record; ``None`` writes no edition and no lookup date."""
    record = lookup.record
    name = cyrillic_name(_name_to_store(lookup, edition))
    # A stored name that is not the book's author is replaced, as if absent.
    if name and not stored_author_name(record):
        report.learn(record, AUTHOR_NAME_FIELD, name)
        report.author_name_learned += 1
    if edition is None:
        report.not_completed += 1
        return
    report.learn(record, RUSSIAN_EDITION_FIELD, dict(edition))
    report.learn(record, LOOKUP_DATE_FIELD, today.isoformat())
    count = str(edition["status"])
    setattr(report, count, getattr(report, count) + 1)


def _add_litres_detail(edition: dict[str, Any], group: TitleGroup, sources: _Sources) -> None:
    """Fill a confirmed LitRes edition's ISBN and publisher from its detail; on failure they stay empty."""
    evidence = next(
        (entry for entry in group.entries if entry.source == SOURCE_LITRES and entry.url == edition["evidence_url"]),
        None,
    )
    if evidence is None or not evidence.source_id:
        return
    try:
        detail = sources.ask(SOURCE_LITRES, litres_art_url(evidence.source_id), parse_litres_art)
    except (_SourceUnavailable, _BudgetExhausted):
        return
    edition["isbn"], edition["publisher"] = detail.isbn, detail.publisher


def _decide_book(
    lookup: _Lookup, answer: Mapping[str, Any] | None, sources: _Sources, today: date
) -> dict[str, Any] | None:
    """The record for one book, or ``None`` when it could not be completed tonight."""
    if not lookup.groups:
        return build_no_find(today) if lookup.complete else None
    if answer is None or _candidate_id(lookup.record) not in answer:
        return None
    number = answer[_candidate_id(lookup.record)]
    group = lookup.groups[number - 1] if isinstance(number, int) and 1 <= number <= len(lookup.groups) else None
    edition = decide(
        group,
        author_name=lookup.author_name,
        latin_author=_first_author(lookup.record),
        first_year=first_published_year(lookup.record),
        today=today,
    )
    if edition["status"] != STATUS_CONFIRMED:
        return edition if lookup.complete else None
    if group is not None:
        _add_litres_detail(edition, group, sources)
    return edition


def _valid_number(number: Any, count: int) -> bool:
    """True for ``None`` (none of them) or a number of one of the ``count`` titles shown."""
    return number is None or (isinstance(number, int) and not isinstance(number, bool) and 1 <= number <= count)


def _decide_chunk(
    lookups: Sequence[_Lookup],
    matcher: SameWorkMatcher | None,
    sources: _Sources,
    *,
    today: date,
    deadline: float,
    monotonic: Callable[[], float],
    report: CompletionReport,
) -> None:
    asked = [lookup for lookup in lookups if lookup.groups]
    answer: Any = None
    if asked and matcher is not None and deadline - monotonic() >= MIN_MATCH_SECONDS:
        items = [match_item(lookup.record, lookup.groups) for lookup in asked]
        raw = _ask_matcher(matcher, items, deadline, monotonic)
        if isinstance(raw, Mapping):
            counts = {item["candidate_id"]: len(item["russian_titles"]) for item in items}
            answer = {key: value for key, value in raw.items() if key in counts and _valid_number(value, counts[key])}
    # Every asked book without a validated answer: no answer at all, or one
    # that left the book out or named a number outside its list. A null is
    # an answer.
    report.match_unavailable += sum(
        1 for lookup in asked if answer is None or _candidate_id(lookup.record) not in answer
    )
    for lookup in lookups:
        edition = _decide_book(lookup, answer, sources, today)
        confirmed = edition is not None and edition["status"] == STATUS_CONFIRMED
        report.found_by_proposed_spelling += int(confirmed and lookup.proposed_found)
        _store(lookup, edition, today, report)


def complete_russian_editions(
    records: Sequence[dict[str, Any]],
    *,
    fetcher: SourceFetcher | None,
    matcher: SameWorkMatcher | None,
    today: date,
    proposer: AuthorSpellingProposer | None = None,
    budget_seconds: float = STAGE_BUDGET_SECONDS,
    max_books: int = MAX_BOOKS,
    max_livelib_searches: int = MAX_LIVELIB_SEARCHES,
    enabled_sources: Sequence[str] = SOURCES,
    monotonic: Callable[[], float] = elapsed_time.monotonic,
    sleeper: Callable[[float], None] = elapsed_time.sleep,
    progress: Callable[[int, int], None] | None = None,
) -> CompletionReport:
    """Learn Russian editions for ``records`` (already ordered) in place and report what happened.

    ``progress``, when given, is told the books tried so far and the editions
    confirmed so far after each book is looked up and after each batch is
    decided. It only observes: it changes nothing the pass does.
    ``proposer``, when given, is asked for author spellings once per batch
    (:func:`_propose_spellings`); without it only the sources give names.
    """
    report = CompletionReport()
    deadline = monotonic() + budget_seconds
    todo: list[dict[str, Any]] = []
    for record in records:
        report.considered += 1
        if _decided(record):
            report.skipped_decided += 1
        elif _is_settled(record, today):
            report.skipped_settled += 1
        elif len(todo) >= max_books:
            report.over_ceiling += 1
        else:
            todo.append(record)
    if fetcher is None:
        report.not_completed += len(todo)
        return report
    ceilings = {SOURCE_LIVELIB: max_livelib_searches}
    sources = _Sources(fetcher, enabled_sources, report, deadline, monotonic, sleeper, today, ceilings)
    tried = 0
    proposals: dict[str, list[str]] = {}

    def tell() -> None:
        if progress is not None:
            progress(tried, report.confirmed)

    for start in range(0, len(todo), MATCH_BATCH_SIZE):
        chunk = todo[start : start + MATCH_BATCH_SIZE]
        lookups: list[_Lookup] = []
        _propose_spellings(proposer, chunk, proposals, deadline=deadline, monotonic=monotonic, report=report)
        try:
            for record in chunk:
                _mark_attempt(record, today, report)
                lookups.append(look_up(record, sources, proposals.get(_first_author(record), [])))
                tried += 1
                tell()
        except _BudgetExhausted:
            report.budget_exhausted += len(todo) - start - len(lookups)
            _decide_chunk(lookups, matcher, sources, today=today, deadline=deadline, monotonic=monotonic, report=report)
            tell()
            return report
        _decide_chunk(lookups, matcher, sources, today=today, deadline=deadline, monotonic=monotonic, report=report)
        tell()
    return report


# ── Production dependencies ──────────────────────────────────────────────


class LiveSourceFetcher:
    """Production fetcher: one plain request per call with the honest client name, through the Web Door (#1394).

    The State Library goes through the existing session, token and POST of
    :func:`autoscout.russian_editions.rsl_live_search_response`; ``target``
    is then its query. Every other source gets a GET of ``target``
    (:func:`autoscout.russian_editions.door_response`): the door keeps its
    Host Policy entry's pause, and its wait comes out of *timeout*.
    HTTP 401, 403 and 429 are blocks; every other failure is a failure,
    including any transport error from any source (a reset, a timeout, an
    incomplete read), a request the door refuses and a door wait that does not
    fit in *timeout*: it never ends the pass. A failure with nothing sent to the
    source says so (``SourceAnswer.sent``): the pass does not count it as a request made.
    """

    def fetch(self, source: str, target: str, *, timeout: float) -> SourceAnswer:
        try:
            return self._fetch(source, target, timeout=timeout)
        except (OSError, http.client.HTTPException, ValueError):
            return SourceAnswer(OUTCOME_FAILED)

    def _fetch(self, source: str, target: str, *, timeout: float) -> SourceAnswer:
        from autoscout.russian_editions import door_response
        from autoscout.russian_editions import nothing_sent

        if source == SOURCE_RSL:
            from autoscout.russian_editions import UnsentReason
            from autoscout.russian_editions import rsl_live_search_response

            text, reason = rsl_live_search_response({"timeout_seconds": timeout, "user_agent": CLIENT_NAME}, target)
            if isinstance(reason, UnsentReason):
                return SourceAnswer(OUTCOME_FAILED, sent=False)
            if reason:
                return SourceAnswer(OUTCOME_BLOCKED if "blocked" in reason.lower() else OUTCOME_FAILED)
            return SourceAnswer(OUTCOME_ANSWERED, text)
        request = Request(target, headers={"User-Agent": CLIENT_NAME, "Accept": "text/html,application/json"})
        try:
            with door_response(request, timeout) as response:
                body = response.read(MAX_RESPONSE_BYTES)
                charset = response.headers.get_content_charset() or "utf-8"
        except HTTPError as error:
            return SourceAnswer(OUTCOME_BLOCKED if error.code in {401, 403, 429} else OUTCOME_FAILED)
        except URLError as error:
            return SourceAnswer(OUTCOME_FAILED, sent=not nothing_sent(error))
        except (TimeoutError, OSError, ValueError):
            return SourceAnswer(OUTCOME_FAILED)
        return SourceAnswer(OUTCOME_ANSWERED, body.decode(charset, errors="replace"))


def _run_codex_subprocess(command: list[str], **kwargs: Any) -> Any:
    """Run the Codex CLI. Tests replace this seam entirely."""
    import subprocess

    return subprocess.run(command, **kwargs)


class CodexSameWorkMatcher:
    """Production matcher: one batched model call, no web search, built as :class:`CodexOriginalTitleProposer`.

    A timeout, a spawn failure, a non-zero exit, and an unparsable or
    schema-invalid response each answer ``None``: no exception escapes and
    no process output or path is stored or printed.
    """

    def __init__(
        self,
        timeout_seconds: float = MATCH_CALL_TIMEOUT_SECONDS,
        *,
        runner: Callable[..., Any] | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        from autoscout.description_adjudication import _bounded_reasoning_effort
        from autoscout.original_edition_completion import _pinned_model_and_effort

        self._timeout_seconds = float(timeout_seconds)
        self._runner = runner or _run_codex_subprocess
        self._client = description_model_client()
        pinned_model, pinned_effort = _pinned_model_and_effort()
        self._model = str(pinned_model if model is None else model).strip()
        self._reasoning_effort = _bounded_reasoning_effort(
            pinned_effort if reasoning_effort is None else reasoning_effort
        )

    def match(self, items: Sequence[Mapping[str, Any]], *, timeout: float) -> dict[str, int | None] | None:
        payload = [{key: item[key] for key in MATCH_ITEM_FIELDS if key in item} for item in items]
        counts = {str(item.get("candidate_id", "")): len(item.get("russian_titles") or []) for item in payload}
        with tempfile.TemporaryDirectory(prefix="autoscout-russian-edition-") as temporary:
            isolated = Path(temporary)
            response_path = isolated / MATCH_RESPONSE_FILENAME
            (isolated / MATCH_ITEMS_FILENAME).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            schema_path = isolated / MATCH_SCHEMA_FILENAME
            schema_path.write_text(json.dumps(MATCH_RESPONSE_SCHEMA), encoding="utf-8")
            request = ModelRequest(
                prompt=MATCH_PROMPT,
                response_path=response_path,
                model=self._model,
                reasoning_effort=self._reasoning_effort,
                working_dir=isolated,
                output_schema_path=schema_path,
                isolated=True,
                input_files=(MATCH_ITEMS_FILENAME,),
                purpose="russian_edition_completion",
            )
            result = self._client.run(request, timeout=min(float(timeout), self._timeout_seconds), runner=self._runner)
            if result.status is not ModelCallStatus.ANSWERED:
                return None
        return validate_match_response(result.payload, counts)


class CodexAuthorSpellingProposer:
    """Production spelling proposer (#1300): one batched model call, no web search, built as :class:`CodexSameWorkMatcher`.

    The model is given the Latin author names alone: no title, description,
    candidate id or editorial field. A timeout, a spawn failure, a non-zero
    exit, and an unparsable or schema-invalid response each answer ``None``:
    no exception escapes and no process output or path is stored or printed.
    """

    def __init__(
        self,
        timeout_seconds: float = SPELLING_CALL_TIMEOUT_SECONDS,
        *,
        runner: Callable[..., Any] | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        from autoscout.description_adjudication import _bounded_reasoning_effort
        from autoscout.original_edition_completion import _pinned_model_and_effort

        self._timeout_seconds = float(timeout_seconds)
        self._runner = runner or _run_codex_subprocess
        self._client = description_model_client()
        pinned_model, pinned_effort = _pinned_model_and_effort()
        self._model = str(pinned_model if model is None else model).strip()
        self._reasoning_effort = _bounded_reasoning_effort(
            pinned_effort if reasoning_effort is None else reasoning_effort
        )

    def propose(self, authors: Sequence[str], *, timeout: float) -> dict[str, list[str]] | None:
        payload = [str(author) for author in authors]
        with tempfile.TemporaryDirectory(prefix="autoscout-russian-spelling-") as temporary:
            isolated = Path(temporary)
            response_path = isolated / MATCH_RESPONSE_FILENAME
            (isolated / SPELLING_AUTHORS_FILENAME).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            schema_path = isolated / MATCH_SCHEMA_FILENAME
            schema_path.write_text(json.dumps(SPELLING_RESPONSE_SCHEMA), encoding="utf-8")
            request = ModelRequest(
                prompt=SPELLING_PROMPT,
                response_path=response_path,
                model=self._model,
                reasoning_effort=self._reasoning_effort,
                working_dir=isolated,
                output_schema_path=schema_path,
                isolated=True,
                input_files=(SPELLING_AUTHORS_FILENAME,),
                purpose="russian_edition_author_spelling",
            )
            result = self._client.run(request, timeout=min(float(timeout), self._timeout_seconds), runner=self._runner)
            if result.status is not ModelCallStatus.ANSWERED:
                return None
        return validate_spelling_response(result.payload, set(payload))


# ── State files ──────────────────────────────────────────────────────────


def _copy_learned_fields(history_record: Mapping[str, Any], row: dict[str, Any]) -> bool:
    """Fill-only copy of the learned fields onto one snapshot row; True when the row changed."""
    copied = False
    edition = history_record.get(RUSSIAN_EDITION_FIELD)
    if validate_russian_edition(edition) and not is_confirmed(row.get(RUSSIAN_EDITION_FIELD)):
        if row.get(RUSSIAN_EDITION_FIELD) != edition:
            row[RUSSIAN_EDITION_FIELD] = copy.deepcopy(edition)
            copied = True
        if LOOKUP_DATE_FIELD in history_record and row.get(LOOKUP_DATE_FIELD) != history_record[LOOKUP_DATE_FIELD]:
            row[LOOKUP_DATE_FIELD] = history_record[LOOKUP_DATE_FIELD]
            copied = True
    # Only a name that is the book's author is projected, over a row's name that is not.
    name = stored_author_name(history_record)
    if name and not stored_author_name(row, _first_author(history_record)):
        row[AUTHOR_NAME_FIELD] = name
        copied = True
    for name in (ATTEMPT_DATE_FIELD, LIVELIB_SEARCH_DATE_FIELD):
        dated = history_record.get(name)
        if isinstance(dated, str) and dated and row.get(name) != dated:
            row[name] = dated
            copied = True
    return copied


def _has_confirmed_edition(record: Mapping[str, Any]) -> bool:
    return is_confirmed(record.get(RUSSIAN_EDITION_FIELD))


def _older_than_fresh(fresh: Mapping[str, Any], learned: Mapping[str, Any], name: str) -> bool:
    """True when Candidate History already holds a later date in ``name`` than this pass learned."""
    there, ours = _date_field(fresh, name), _date_field(learned, name)
    return there is not None and (ours is None or ours < there)


def _merge_into_fresh(fresh: dict[str, Any], learned: Mapping[str, Any]) -> None:
    """Merge what this pass learned for one record into the record as Candidate History holds it now.

    ``learned`` holds only the fields this pass set (:meth:`CompletionReport.learn`).
    The edition and its lookup date follow this pass unless history holds a
    confirmed edition or a later lookup; the attempt date unless history
    holds a later one, and so the LiveLib search date; the author name only fills a field that is empty or
    holds a name that is not the book's author. Nothing
    this pass did not set is written or removed.
    """
    edition = learned.get(RUSSIAN_EDITION_FIELD)
    if (
        validate_russian_edition(edition)
        and not is_confirmed(fresh.get(RUSSIAN_EDITION_FIELD))
        and not _older_than_fresh(fresh, learned, LOOKUP_DATE_FIELD)
    ):
        fresh[RUSSIAN_EDITION_FIELD] = copy.deepcopy(edition)
        if LOOKUP_DATE_FIELD in learned:
            fresh[LOOKUP_DATE_FIELD] = learned[LOOKUP_DATE_FIELD]
    name = cyrillic_name(learned.get(AUTHOR_NAME_FIELD))
    if name and not stored_author_name(fresh):
        fresh[AUTHOR_NAME_FIELD] = name
    for dated in (ATTEMPT_DATE_FIELD, LIVELIB_SEARCH_DATE_FIELD):
        if dated in learned and not _older_than_fresh(fresh, learned, dated):
            fresh[dated] = learned[dated]


_seal_finalization = seal_finalization

_LEARNED_FIELD_SPEC = LearnedFieldSpec(
    fields=LEARNED_FIELDS,
    already_filled=_has_confirmed_edition,
    copy_to_row=_copy_learned_fields,
    report_filename=REPORT_FILENAME,
    seal_pending_filename=_SEAL_PENDING_FILENAME,
    label="Russian-edition completion",
    project=lambda history, rows, aliases: project_russian_editions(history, rows, aliases),
    seal=lambda output_dir, store: _seal_finalization(output_dir, store),
    merge_record=_merge_into_fresh,
)


def project_russian_editions(
    history: Sequence[dict[str, Any]], rows: Sequence[Mapping[str, Any]], aliases: Mapping[str, Any] | None = None
) -> tuple[list[dict[str, Any]], int]:
    """Copy learned Russian editions from history onto snapshot rows; return the rows and how many changed."""
    return project_fields(history, rows, aliases, _LEARNED_FIELD_SPEC)


def run_russian_edition_completion(
    output_dir: Path,
    state_dir: Path,
    *,
    effective_date: str,
    scope: str = SCOPE_UNDECIDED,
    fetcher: SourceFetcher | None = None,
    matcher: SameWorkMatcher | None = None,
    proposer: AuthorSpellingProposer | None = None,
    dry_run: bool = False,
    publish_lock: Callable[[], Any] | None = None,
    weekly_run_check: Callable[[], bool] | None = None,
    budget_seconds: float = STAGE_BUDGET_SECONDS,
    max_books: int = MAX_BOOKS,
    max_livelib_searches: int = MAX_LIVELIB_SEARCHES,
    enabled_sources: Sequence[str] = SOURCES,
    monotonic: Callable[[], float] = elapsed_time.monotonic,
    sleeper: Callable[[float], None] = elapsed_time.sleep,
    state_store: StateStore | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Learn Russian editions for the selected records and persist them.

    ``scope="current"`` takes this run's candidates; ``scope="undecided"``
    every record without an editor decision. Decided books are skipped in
    both. History and the latest snapshot are written first, then the
    current snapshot, then, outside ``publish_lock``, the report file; a
    failure to write it is noted in the result (``report_file``), never
    raised. ``dry_run`` writes nothing.
    ``weekly_run_check`` is asked under the lock immediately before the
    first write; when it answers true nothing is written and the result is
    ``{"status": "refused", "reason": "weekly_run_in_progress"}``.
    ``proposer`` and ``progress`` are passed to :func:`complete_russian_editions`.
    """
    if scope not in {SCOPE_CURRENT, SCOPE_UNDECIDED}:
        raise ValueError(f"unknown scope: {scope}")
    unknown = set(enabled_sources) - set(SOURCES)
    if unknown:
        raise ValueError(f"unknown sources: {sorted(unknown)}")
    if not set(enabled_sources) & set(CATALOGUE_SOURCES):
        # Without the State Library or LitRes nothing can be confirmed.
        raise ValueError("no catalogue source enabled: enable rsl or litres")
    today = date.fromisoformat(effective_date)
    store = state_store if state_store is not None else open_state_store(state_dir)
    history = read_history(store)
    if history is None:
        return {"status": "input_failed", "reason": "invalid_candidate_history"}
    current = read_json_or_default(output_dir / "scouting-candidates.json", [])
    current = current if isinstance(current, list) else []
    aliases = load_aliases(store)
    selected = order_records(select_records(history, scope, current, aliases), current, history, aliases)
    report = complete_russian_editions(
        selected,
        fetcher=fetcher,
        matcher=matcher,
        proposer=proposer,
        today=today,
        budget_seconds=budget_seconds,
        max_books=max_books,
        max_livelib_searches=max_livelib_searches,
        enabled_sources=enabled_sources,
        monotonic=monotonic,
        sleeper=sleeper,
        progress=progress,
    )
    result: dict[str, Any] = {
        "status": "ok",
        "scope": scope,
        "dry_run": dry_run,
        "enabled_sources": [source for source in SOURCES if source in set(enabled_sources)],
        **report.as_dict(),
    }
    if dry_run:
        return result
    try:
        persist_learned_fields(
            output_dir,
            store,
            spec=_LEARNED_FIELD_SPEC,
            # Only what this pass set: a value the selected record already held
            # may be older than what another writer stored meanwhile.
            selected=[{"identity_key": key, **fields} for key, fields in report.learned.items()],
            touched=report.touched,
            changed=bool(report.touched),
            result=result,
            effective_date=effective_date,
            publish_lock=_guarded_lock(publish_lock, weekly_run_check),
            # The report file is a diagnostic: written outside the lock (the
            # weekly run's report transaction), and a failure to write it
            # never stops the run.
            report_outside_lock=True,
        )
    except _WeeklyRunStarted:
        return {"status": "refused", "reason": WEEKLY_RUN_IN_PROGRESS}
    return result


# ── The weekly stage ─────────────────────────────────────────────────────


def _kept_alive_call(
    call: Callable[[], Any], keepalive: Callable[[], None], tick_seconds: float, thread_name_prefix: str
) -> Any:
    """``call()`` on a worker, waited on in slices of ``tick_seconds`` with ``keepalive`` between them.

    The answer and any exception are the call's own.
    """
    from autoscout.bounded_workers import DaemonThreadPool

    pool = DaemonThreadPool(1, thread_name_prefix=thread_name_prefix)
    try:
        future = pool.submit(call)
        while not future.done():
            try:
                future.result(timeout=tick_seconds)
            except TimeoutError:
                # An expired slice, or the worker's own TimeoutError: done() tells them apart.
                if future.done():
                    break
                keepalive()
        return future.result()
    finally:
        pool.shutdown(wait=False)


class _KeptAliveMatcher:
    """A matcher whose call runs on a worker while the caller keeps the progress snapshot fresh.

    A model call can take ``MATCH_CALL_TIMEOUT_SECONDS`` and be retried once,
    longer than the doctor's stale-snapshot threshold. The call is waited on
    in slices, as the description stages wait on theirs
    (:meth:`autoscout.progress_snapshot.CandidateProgressSnapshot.collect`),
    and ``keepalive`` is called between slices; the writer throttles the
    file and the operator's heartbeat lines as it does for every publish.
    The answer and any exception are the matcher's own.
    """

    def __init__(
        self, matcher: SameWorkMatcher, keepalive: Callable[[], None], *, tick_seconds: float = KEEPALIVE_TICK_SECONDS
    ) -> None:
        self._matcher = matcher
        self._keepalive = keepalive
        self._tick_seconds = tick_seconds

    def match(self, items: Sequence[Mapping[str, Any]], *, timeout: float) -> dict[str, int | None] | None:
        answer: dict[str, int | None] | None = _kept_alive_call(
            lambda: self._matcher.match(items, timeout=timeout),
            self._keepalive,
            self._tick_seconds,
            "autoscout-russian-edition-match-",
        )
        return answer


class _KeptAliveProposer:
    """A spelling proposer kept alive as :class:`_KeptAliveMatcher` keeps a matcher: its call can take a minute."""

    def __init__(
        self,
        proposer: AuthorSpellingProposer,
        keepalive: Callable[[], None],
        *,
        tick_seconds: float = KEEPALIVE_TICK_SECONDS,
    ) -> None:
        self._proposer = proposer
        self._keepalive = keepalive
        self._tick_seconds = tick_seconds

    def propose(self, authors: Sequence[str], *, timeout: float) -> dict[str, list[str]] | None:
        answer: dict[str, list[str]] | None = _kept_alive_call(
            lambda: self._proposer.propose(authors, timeout=timeout),
            self._keepalive,
            self._tick_seconds,
            "autoscout-russian-edition-spelling-",
        )
        return answer


class ProductionRussianEditionCompletionStage:
    """The live weekly stage: every undecided book, the live sources, the Codex matcher and spelling proposer, the heartbeat.

    Built as :class:`autoscout.original_edition_completion.ProductionOriginalEditionCompletionStage`.
    The weekly workflow starts it only when the weekly config's switch is on
    (:mod:`autoscout.russian_edition_settings`) and names its config through
    :meth:`set_config_path`, from which the stage reads its limits. It writes
    through the run's State Store; the report transaction the workflow
    hands it as ``publish_lock`` is taken only around the write, never
    during the lookups. It passes no ``weekly_run_check``: it is the weekly
    run. The workflow may cap its budget at the time left in the run. The
    heartbeat counts books tried and editions confirmed, never a title, and
    the snapshot stays fresh during a model call.
    """

    def __init__(
        self,
        fetcher_factory: Callable[[], SourceFetcher | None] = LiveSourceFetcher,
        matcher_factory: Callable[[], SameWorkMatcher | None] = CodexSameWorkMatcher,
        proposer_factory: Callable[[], AuthorSpellingProposer | None] = CodexAuthorSpellingProposer,
        *,
        monotonic: Callable[[], float] = elapsed_time.monotonic,
        sleeper: Callable[[float], None] = elapsed_time.sleep,
    ) -> None:
        self._fetcher_factory = fetcher_factory
        self._matcher_factory = matcher_factory
        self._proposer_factory = proposer_factory
        self._monotonic = monotonic
        self._sleeper = sleeper
        self._config_path: Path | None = None
        self._presentation: Callable[[dict[str, Any]], None] | None = None
        self._failure_recorder: Callable[[str, str], None] | None = None

    def set_config_path(self, config_path: Path | None) -> None:
        self._config_path = config_path

    def set_snapshot_progress_presentation(self, presentation: Callable[[dict[str, Any]], None] | None) -> None:
        self._presentation = presentation

    def set_progress_snapshot_failure_recorder(self, recorder: Callable[[str, str], None] | None) -> None:
        self._failure_recorder = recorder

    def _settings(self) -> WeeklySettings:
        if self._config_path is None:
            return WeeklySettings()
        config = read_json(Path(self._config_path))
        if not isinstance(config, Mapping):
            raise ValueError("the weekly config is not a JSON object")
        return weekly_settings(config)

    def complete(
        self,
        output_dir: Path,
        state_dir: Path,
        *,
        effective_date: str,
        state_store: StateStore | None = None,
        publish_lock: Callable[[], Any] | None = None,
        budget_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Run the pass; ``budget_seconds``, when given, caps the configured budget (the run's time left)."""
        from autoscout.progress_snapshot import ProgressSnapshotWriter

        try:
            settings = self._settings()
        except (OSError, ValueError):
            # The config validator names the key; the run goes on without this stage.
            return {"status": "failed", "reason": INVALID_WEEKLY_CONFIG}
        budget = STAGE_BUDGET_SECONDS if settings.budget_seconds is None else settings.budget_seconds
        if budget_seconds is not None:
            budget = min(budget, budget_seconds)
        started = self._monotonic()
        writer = ProgressSnapshotWriter(
            output_dir,
            monotonic=self._monotonic,
            failure_recorder=self._failure_recorder,
            presentation=self._presentation,
        )

        counts = {"tried": 0, "found": 0}

        def rows_now(*, running: bool) -> list[dict[str, Any]]:
            # One row per book tried, the first ``found`` of them marked; no title, author or source text.
            rows: list[dict[str, Any]] = [
                {"source_name": "Russian editions", "state": "finished", "found": index < counts["found"]}
                for index in range(counts["tried"])
            ]
            if running:
                # The pass is at work for as long as it runs; the heartbeat counts finished books only.
                rows.append({"source_name": "Russian editions", "state": "in_flight"})
            return rows

        def publish(*, running: bool) -> None:
            writer.publish(
                stage=STAGE_NAME,
                status="running" if running else "finished",
                elapsed_seconds=self._monotonic() - started,
                rows=rows_now(running=running),
                stage_budget_seconds=budget,
            )

        def on_progress(tried: int, found: int) -> None:
            counts.update(tried=tried, found=found)
            publish(running=True)

        def keepalive() -> None:
            # Not forced: the file is rewritten at the writer's interval, the heartbeat at its own.
            writer.publish(
                stage=STAGE_NAME,
                status="running",
                elapsed_seconds=self._monotonic() - started,
                rows=rows_now(running=True),
                force=False,
                stage_budget_seconds=budget,
            )

        publish(running=True)
        matcher = self._matcher_factory()
        proposer = self._proposer_factory()
        result = run_russian_edition_completion(
            output_dir,
            state_dir,
            effective_date=effective_date,
            scope=SCOPE_UNDECIDED,
            fetcher=self._fetcher_factory(),
            matcher=None if matcher is None else _KeptAliveMatcher(matcher, keepalive),
            proposer=None if proposer is None else _KeptAliveProposer(proposer, keepalive),
            publish_lock=publish_lock,
            budget_seconds=budget,
            max_books=MAX_BOOKS if settings.max_books is None else settings.max_books,
            max_livelib_searches=(
                MAX_LIVELIB_SEARCHES if settings.max_livelib_searches is None else settings.max_livelib_searches
            ),
            enabled_sources=settings.enabled_sources,
            monotonic=self._monotonic,
            sleeper=self._sleeper,
            state_store=state_store,
            progress=on_progress,
        )
        publish(running=False)
        return result

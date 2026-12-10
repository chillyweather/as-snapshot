"""The source statistics of the review page's «Источники» tab (issue #1296).

One pure function turns Candidate History, the configured portfolio and the
run date into one plain-data structure, which the review page embeds as JSON
and draws with its own inline script. Nothing here reads a clock or a file.

The counting rules are those of the source yield report (#1055), reused from
``autoscout.source_yield_report``: a book counts once for each source that
reported it; a book is decided when it carries an editor status; useful means
one of ``USEFUL_STATUSES``; a source's share is useful divided by decided. The
sections (active, annual, retired, not in the portfolio), "only here" and the
proposed retirement verdict come from that report as well.

What this module adds:

* Dating. Every book is dated by its ``first_seen_date``, the day it first
  appeared in AutoScout, for the all-sources series and for each source's
  series alike. That is the limit of the history: it does not keep the day
  each source first reported a book. ``source_check_date`` cannot stand in
  for it, because a run replaces a book's ``source_evidence`` and the check
  date moves with every later report. So for a source that reported a book
  later than another source did, the book stands in a month earlier than
  this source's own report.
* Archive backfill. Books imported from archives (``archive_backfill``) count
  in every total but are left out of everything dated: the monthly dynamics,
  the six-month trend, the last book date and the 28-day comparison. Their
  dates are those of the archive, not of live collection.
* The run date. A book first seen after the run date is left out of
  everything dated too, so the page never shows a day it has not reached.
* The 28-day comparison. The last 28 days end on the run date, inclusive; the
  28 days before them end the day before the last 28 begin.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field
from datetime import date
from datetime import timedelta
from typing import Any

from autoscout.editor_decisions import EDITOR_STATUSES
from autoscout.html_review import linkable_url
from autoscout.html_review import source_country_key
from autoscout.html_review import url_host
from autoscout.source_yield_report import MAX_USEFUL_PERCENT
from autoscout.source_yield_report import MIN_DECIDED_BOOKS
from autoscout.source_yield_report import NEAR_MAX_USEFUL_PERCENT
from autoscout.source_yield_report import NEAR_MIN_DECIDED_BOOKS
from autoscout.source_yield_report import SECTION_ACTIVE
from autoscout.source_yield_report import SECTION_ANNUAL
from autoscout.source_yield_report import SECTION_RETIRED
from autoscout.source_yield_report import SECTION_UNLISTED
from autoscout.source_yield_report import USEFUL_STATUSES
from autoscout.source_yield_report import VERDICT_CLOSE
from autoscout.source_yield_report import VERDICT_MEETS_RULE
from autoscout.source_yield_report import SourceYield
from autoscout.source_yield_report import book_source_names
from autoscout.source_yield_report import build_source_yield_report

# A share of useful books means something only over enough decided books. The
# best and worst lists rank only the sources with at least this many, and the
# scatter chart draws the others weaker.
MIN_DECIDED_FOR_RANKING = 10
# How many sources each of the best and worst lists names.
RANKING_LENGTH = 5
# The comparison window of «Где мы сейчас», in days, ending on the run date.
RECENT_WINDOW_DAYS = 28
# The months the table's trend sparkline covers, the run date's month last.
TREND_MONTHS = 6

# The decision buckets of every chart, in stacking order.
BUCKET_USEFUL = "useful"
BUCKET_KNOWN = "already_known"
BUCKET_REJECTED = "rejected"
BUCKET_UNDECIDED = "undecided"
BUCKETS = (BUCKET_USEFUL, BUCKET_KNOWN, BUCKET_REJECTED, BUCKET_UNDECIDED)

STATUS_LABELS = {
    SECTION_ACTIVE: "Активный",
    SECTION_ANNUAL: "Ежегодный",
    SECTION_RETIRED: "Отключён",
    SECTION_UNLISTED: "Нет в портфеле",
}
# The muted mark beside a source that is not active, wherever it is named outside the table.
STATUS_MARKS = {
    SECTION_ANNUAL: "ежегодный",
    SECTION_RETIRED: "отключён",
    SECTION_UNLISTED: "нет в портфеле",
}
# The sections still collected: the worst list ranks only these, since only they can still be acted on.
COLLECTED_SECTIONS = frozenset({SECTION_ACTIVE, SECTION_ANNUAL})
VERDICT_LABELS = {
    VERDICT_MEETS_RULE: "Под правило отключения",
    VERDICT_CLOSE: "Близко к правилу",
}
FAMILY_LABELS = {
    "award": "Премия",
    "bestseller/ranking": "Бестселлеры и рейтинги",
    "media/curated list": "Медиа и подборки",
    "reader-interest": "Читательский интерес",
    "audiobook ranking": "Рейтинг аудиокниг",
    "rights/deal": "Сделки и права",
    "publisher/forthcoming": "Анонсы издательств",
}
UNKNOWN_FAMILY_LABEL = "Тип не указан"
# Spellings of one country in the portfolio and the evidence, folded to one.
_COUNTRY_ALIASES = {"usa": "United States", "uk": "United Kingdom", "czech republic": "Czechia"}
COUNTRY_LABELS = {
    "Argentina": "Аргентина",
    "Australia": "Австралия",
    "Brazil": "Бразилия",
    "Canada": "Канада",
    "Czechia": "Чехия",
    "France": "Франция",
    "Germany": "Германия",
    "Italy": "Италия",
    "Japan": "Япония",
    "Netherlands": "Нидерланды",
    "Norway": "Норвегия",
    "Poland": "Польша",
    "South Korea": "Южная Корея",
    "Spain": "Испания",
    "United Kingdom": "Великобритания",
    "United States": "США",
}
UNKNOWN_COUNTRY_LABEL = "Страна не указана"
_CANONICAL_COUNTRIES = {name.casefold(): name for name in COUNTRY_LABELS} | _COUNTRY_ALIASES


def _iso_date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def _bucket(status: str) -> str:
    if status in USEFUL_STATUSES:
        return BUCKET_USEFUL
    if status == "already_known":
        return BUCKET_KNOWN
    if status == "reject":
        return BUCKET_REJECTED
    return BUCKET_UNDECIDED


def _evidence(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    value = record.get("source_evidence")
    items = [value] if isinstance(value, Mapping) else value if isinstance(value, list) else []
    return [item for item in items if isinstance(item, Mapping)]


def is_archive_backfill(record: Mapping[str, Any]) -> bool:
    """True for a book imported from an archive: counted in totals, left out of everything dated."""
    return bool(record.get("archive_backfill"))


def _month(day: date) -> str:
    return day.isoformat()[:7]


def _months_between(first: str, last: str) -> list[str]:
    year, month = int(first[:4]), int(first[5:7])
    months = []
    while f"{year:04d}-{month:02d}" <= last:
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return months


def _empty_counts() -> dict[str, int]:
    return dict.fromkeys(BUCKETS, 0)


def _figures(counts: Mapping[str, int]) -> dict[str, Any]:
    """Books, decided, useful, undecided and the share of useful among decided (``None`` with none decided)."""
    books = sum(counts[bucket] for bucket in BUCKETS)
    undecided = counts[BUCKET_UNDECIDED]
    decided = books - undecided
    useful = counts[BUCKET_USEFUL]
    return {
        "books": books,
        "decided": decided,
        "useful": useful,
        "undecided": undecided,
        "already_known": counts[BUCKET_KNOWN],
        "rejected": counts[BUCKET_REJECTED],
        "share": (useful / decided) if decided else None,
    }


def _country_name(value: Any) -> str:
    """One spelling per country: «USA», «usa» and «United States» all read «United States»."""
    text = str(value or "").strip()
    return _CANONICAL_COUNTRIES.get(text.casefold(), text)


def _source_link_url(value: Any) -> str:
    """An http(s) URL the table can link, with a host that parses; "" for anything else."""
    url = linkable_url(value)
    return url if url and url_host(url) else ""


def _most_common(counter: Counter[str]) -> str:
    # Ties resolve by name, so the result never depends on the history's order.
    return min(counter.items(), key=lambda item: (-item[1], item[0]))[0] if counter else ""


@dataclass
class _SourceMeta:
    """What the portfolio, else the evidence, says about each source: its address, type and country."""

    configured: dict[str, Mapping[str, Any]]
    urls: dict[str, Counter[str]] = field(default_factory=dict)
    families: dict[str, Counter[str]] = field(default_factory=dict)
    countries: dict[str, Counter[str]] = field(default_factory=dict)

    def url(self, name: str) -> str:
        return _source_link_url(self.configured.get(name, {}).get("url")) or _most_common(
            self.urls.get(name, Counter())
        )

    def family(self, name: str) -> str:
        source = self.configured.get(name, {})
        family = str(source.get("family") or source.get("source_family") or "").strip()
        return family or _most_common(self.families.get(name, Counter()))

    def country(self, name: str) -> str:
        """The country the book cards give the source (``source_country_key``), else the portfolio's.

        The evidence's country goes first, as on a card; the portfolio, which a
        card never sees, only fills a source the cards cannot place.
        """
        evidence = _most_common(self.countries.get(name, Counter()))
        if key := source_country_key(name, evidence, self.url(name)):
            return _country_name(key)
        return _country_name(self.configured.get(name, {}).get("country")) or evidence


def _source_meta(records: list[Mapping[str, Any]], portfolio: list[Mapping[str, Any]]) -> _SourceMeta:
    meta = _SourceMeta({str(source.get("name", "")).strip(): source for source in portfolio})
    for record in records:
        for item in _evidence(record):
            name = str(item.get("source_name", "")).strip()
            if not name:
                continue
            if url := _source_link_url(item.get("source_url")):
                meta.urls.setdefault(name, Counter())[url] += 1
            if family := str(item.get("source_family") or "").strip():
                meta.families.setdefault(name, Counter())[family] += 1
            if country := _country_name(item.get("country") or item.get("market")):
                meta.countries.setdefault(name, Counter())[country] += 1
    return meta


@dataclass
class _Tally:
    """The decision buckets of every book, by window, by month and by source, and per type and country."""

    today: date | None
    overview: dict[str, dict[str, int]] = field(
        default_factory=lambda: {"all": _empty_counts(), "recent": _empty_counts(), "previous": _empty_counts()}
    )
    all_months: dict[str, dict[str, int]] = field(default_factory=dict)
    source_months: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)
    last_book: dict[str, str] = field(default_factory=dict)
    groups: dict[str, dict[str, dict[str, int]]] = field(default_factory=lambda: {"family": {}, "country": {}})
    backfill: int = 0

    @property
    def recent_start(self) -> date | None:
        return self.today - timedelta(days=RECENT_WINDOW_DAYS - 1) if self.today else None

    @property
    def previous_start(self) -> date | None:
        return self.today - timedelta(days=2 * RECENT_WINDOW_DAYS - 1) if self.today else None

    def window_of(self, day: date | None) -> str:
        """ "recent", "previous" or "" for a book first seen on *day*."""
        if not day or not self.today or not self.recent_start or not self.previous_start or day > self.today:
            return ""
        if day >= self.recent_start:
            return "recent"
        return "previous" if day >= self.previous_start else ""

    def add(self, record: Mapping[str, Any], meta: _SourceMeta) -> None:
        status = str(record.get("editor_status") or "").strip()
        bucket = _bucket(status if status in EDITOR_STATUSES else "")
        self.overview["all"][bucket] += 1
        archived = is_archive_backfill(record)
        self.backfill += archived
        dated = self.dated(record, archived)
        if dated and (window := self.window_of(dated)):
            self.overview[window][bucket] += 1
        if dated:
            self.all_months.setdefault(_month(dated), _empty_counts())[bucket] += 1
        names = book_source_names(record)
        # A book counts once in a group, however many of the group's sources reported it.
        for kind, keys in (("family", {meta.family(n) for n in names}), ("country", {meta.country(n) for n in names})):
            for key in keys:
                self.groups[kind].setdefault(key, _empty_counts())[bucket] += 1
        if dated is None:
            return
        for name in names:
            self.last_book[name] = max(self.last_book.get(name, ""), dated.isoformat())
            self.source_months.setdefault(name, {}).setdefault(_month(dated), _empty_counts())[bucket] += 1

    def dated(self, record: Mapping[str, Any], archived: bool) -> date | None:
        """The book's ``first_seen_date``, or ``None`` when it is left out of everything dated.

        Archive backfill carries the archive's dates, and a book first seen
        after the run date lies past the page's last day.
        """
        first_seen = _iso_date(record.get("first_seen_date"))
        if archived or first_seen is None or (self.today and first_seen > self.today):
            return None
        return first_seen

    def months(self) -> list[str]:
        """Every month from the first dated book to the run date's month."""
        keys = sorted({*self.all_months, *(month for months in self.source_months.values() for month in months)})
        if self.today:
            keys = [month for month in keys if month <= _month(self.today)]
        return _months_between(keys[0], _month(self.today) if self.today else keys[-1]) if keys else []

    def windows(self) -> dict[str, list[str]]:
        if not self.today or not self.recent_start or not self.previous_start:
            return {"recent": [], "previous": []}
        return {
            "recent": [self.recent_start.isoformat(), self.today.isoformat()],
            "previous": [self.previous_start.isoformat(), (self.recent_start - timedelta(days=1)).isoformat()],
        }


def _bucket_lists(months: Mapping[str, Mapping[str, int]]) -> dict[str, list[int]]:
    """Each month's counts as a list in ``BUCKETS`` order, the form the page's script reads."""
    return {month: [months[month][bucket] for bucket in BUCKETS] for month in sorted(months)}


def _source_entry(entry: SourceYield, meta: _SourceMeta, tally: _Tally, trend_months: list[str]) -> dict[str, Any]:
    name = entry.name
    counts = {
        BUCKET_USEFUL: entry.useful,
        BUCKET_KNOWN: entry.already_known,
        BUCKET_REJECTED: entry.rejected,
        BUCKET_UNDECIDED: entry.books - entry.decided,
    }
    monthly = tally.source_months.get(name, {})
    family, country = meta.family(name), meta.country(name)
    return {
        "name": name,
        "url": meta.url(name),
        "status": entry.section,
        "status_label": STATUS_LABELS[entry.section],
        "status_mark": STATUS_MARKS.get(entry.section, ""),
        "collected": entry.section in COLLECTED_SECTIONS,
        "family": family,
        "family_label": FAMILY_LABELS.get(family, family or UNKNOWN_FAMILY_LABEL),
        "country": country,
        "country_label": COUNTRY_LABELS.get(country, country or UNKNOWN_COUNTRY_LABEL),
        **_figures(counts),
        "only_here": entry.only_here,
        "last_book": tally.last_book.get(name, ""),
        "verdict": entry.verdict,
        "verdict_label": VERDICT_LABELS.get(entry.verdict, ""),
        "ranked": entry.decided >= MIN_DECIDED_FOR_RANKING,
        "months": _bucket_lists(monthly),
        "trend": [
            [sum(monthly.get(month, {}).values()), monthly.get(month, {}).get(BUCKET_USEFUL, 0)]
            for month in trend_months
        ],
    }


def _groups(
    counts_by_key: Mapping[str, Mapping[str, int]],
    sources: list[dict[str, Any]],
    kind: str,
    labels: Mapping[str, str],
    unknown: str,
) -> list[dict[str, Any]]:
    rows = [
        {
            "key": key,
            "label": labels.get(key, key or unknown),
            "sources": sum(1 for source in sources if source[kind] == key and source["books"]),
            **_figures(counts),
        }
        for key, counts in counts_by_key.items()
    ]
    return sorted(rows, key=lambda row: (-row["books"], row["label"]))


def build_source_statistics(
    history: Iterable[Mapping[str, Any]],
    configured_sources: Iterable[Mapping[str, Any]],
    run_date: str,
) -> dict[str, Any]:
    """Count the review page's source statistics as plain, JSON-ready data.

    *run_date* (ISO) ends the 28-day windows and the month axis; it is passed
    in so the result depends on the state alone.
    """
    records = [record for record in history if isinstance(record, Mapping)]
    portfolio = [source for source in configured_sources if isinstance(source, Mapping)]
    yield_report = build_source_yield_report(records, portfolio)
    meta = _source_meta(records, portfolio)
    tally = _Tally(_iso_date(run_date))
    for record in records:
        tally.add(record, meta)
    months = tally.months()
    trend_months = months[-TREND_MONTHS:]
    sources = [_source_entry(entry, meta, tally, trend_months) for entry in yield_report.sources]
    ranked = [source for source in sources if source["ranked"]]
    best = sorted(ranked, key=lambda s: (-s["share"], -s["decided"], s["name"]))[:RANKING_LENGTH]
    # A retired source that did well is worth seeing; one that did badly is already dealt with.
    collected = [source for source in ranked if source["collected"]]
    worst = sorted(collected, key=lambda s: (s["share"], -s["decided"], s["name"]))[:RANKING_LENGTH]
    return {
        "run_date": run_date,
        "rules": {
            "min_decided": MIN_DECIDED_FOR_RANKING,
            "window_days": RECENT_WINDOW_DAYS,
            "trend_months": TREND_MONTHS,
            "rule_min_decided": MIN_DECIDED_BOOKS,
            "rule_max_useful_percent": MAX_USEFUL_PERCENT,
            "near_min_decided": NEAR_MIN_DECIDED_BOOKS,
            "near_max_useful_percent": NEAR_MAX_USEFUL_PERCENT,
        },
        "overview": {key: _figures(counts) for key, counts in tally.overview.items()},
        "windows": tally.windows(),
        "backfill_books": tally.backfill,
        "books_without_source": yield_report.books_without_source,
        "months": months,
        "trend_months": trend_months,
        "all_months": _bucket_lists(tally.all_months),
        "sources": sorted(sources, key=lambda s: (-s["books"], s["name"])),
        "best": [source["name"] for source in best],
        "worst": [source["name"] for source in worst],
        "by_family": _groups(tally.groups["family"], sources, "family", FAMILY_LABELS, UNKNOWN_FAMILY_LABEL),
        "by_country": _groups(tally.groups["country"], sources, "country", COUNTRY_LABELS, UNKNOWN_COUNTRY_LABEL),
    }

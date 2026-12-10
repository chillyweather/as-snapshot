"""The «Источники» tab of the review page (issue #1296): markup, style and script.

``build_html_review`` adds this tab when its summary carries the statistics
of ``autoscout.source_statistics.build_source_statistics``; this module only
draws that data, it counts nothing. The figures, the lists and the tables are
written into the page; the two charts are drawn by the page's own inline
script from a JSON block embedded beside them. Everything is in the page: it
opens from disk with no network.

The style uses only the page's tokens. The four decision colours are those
the book cards give the editor decisions: the green of «Интересно», the grey
of «Уже известно», the red of a rejected book (lightened, since it is most of
every bar) and a neutral grey for books without a decision.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from collections.abc import Sequence
from html import escape
from typing import Any

from autoscout.review_dates import RUSSIAN_MONTHS_NOMINATIVE
from autoscout.review_dates import long_russian_date
from autoscout.review_dates import short_russian_date

SOURCES_TAB = "sources"
SOURCES_TAB_LABEL = "Источники"
SOURCES_TAB_NOTE = (
    "Какие источники приносят книги и сколько из них оказались полезными. "
    "Пересчитывается при каждом обновлении обзора из истории книг и списка источников."
)
SOURCES_DATA_ID = "source-stats-data"

_NBSP = " "
_MONTH_SHORT = tuple(month[:3] for month in RUSSIAN_MONTHS_NOMINATIVE)
# How many of the sources with the most decided books the scatter chart names, besides the best list.
SCATTER_LABELLED_LARGEST = 3


def _n(value: Any) -> str:
    """An integer with a non-breaking space between thousands, as Russian writes it."""
    return f"{int(value or 0):,}".replace(",", _NBSP)


def _share(useful: int, decided: int) -> str:
    return f"{100 * useful / decided:.1f}".replace(".", ",") + f"{_NBSP}%" if decided else "—"


def _month_short(month: str) -> str:
    try:
        return f"{_MONTH_SHORT[int(month[5:7]) - 1]} {month[2:4]}"
    except (ValueError, IndexError):
        return month


def _source_link(source: Mapping[str, Any]) -> str:
    name = escape(str(source.get("name", "")))
    url = str(source.get("url", "") or "")
    if not url:
        return name
    return f'<a href="{escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{name}</a>'


def _kpi(label: str, value: str, recent: str, previous: str) -> str:
    return (
        '<div class="st-kpi">'
        f'<div class="st-kpi-label">{escape(label)}</div>'
        f'<div class="st-kpi-value">{value}</div>'
        '<dl class="st-kpi-cmp">'
        f"<div><dt>Последние 28 дней</dt><dd>{recent}</dd></div>"
        f"<div><dt>28 дней до этого</dt><dd>{previous}</dd></div>"
        "</dl></div>"
    )


def _overview_html(stats: Mapping[str, Any]) -> str:
    overview = stats["overview"]
    every, recent, previous = overview["all"], overview["recent"], overview["previous"]
    window = stats["rules"]["window_days"]
    windows = stats.get("windows") or {}

    def span(key: str) -> str:
        bounds = windows.get(key) or []
        return f"{long_russian_date(bounds[0])} — {long_russian_date(bounds[1])}" if len(bounds) == 2 else ""

    def share_of(figures: Mapping[str, Any]) -> str:
        return (
            f"{_share(figures['useful'], figures['decided'])} "
            f'<span class="st-of">{_n(figures["useful"])} из {_n(figures["decided"])}</span>'
        )

    cards = "".join(
        (
            _kpi("Книг", _n(every["books"]), _n(recent["books"]), _n(previous["books"])),
            _kpi("С решением редактора", _n(every["decided"]), _n(recent["decided"]), _n(previous["decided"])),
            _kpi(
                "Доля полезных среди решённых",
                share_of(every),
                share_of(recent),
                share_of(previous),
            ),
            _kpi("Без решения", _n(every["undecided"]), _n(recent["undecided"]), _n(previous["undecided"])),
        )
    )
    note = (
        f"Сравнение — по дате первого появления книги, без книг, загруженных из архивов: "
        f"последние {window} дней — {escape(span('recent'))}, предыдущие {window} — {escape(span('previous'))}."
    )
    return (
        '<section class="st-panel" aria-labelledby="st-h-overview">'
        '<h3 id="st-h-overview">Где мы сейчас</h3>'
        f'<div class="st-kpis">{cards}</div>'
        f'<p class="st-note">{note}</p>'
        "</section>"
    )


def _status_mark(source: Mapping[str, Any]) -> str:
    """The muted «отключён», «ежегодный» or «нет в портфеле» beside a source that is not active."""
    mark = source.get("status_mark") or ""
    return f' <span class="st-mark">{escape(mark)}</span>' if mark else ""


def _ranking_html(
    title: str, note: str, names: Sequence[str], by_name: Mapping[str, Mapping[str, Any]], top: float
) -> str:
    """One ranked list; *top* is the share a full bar stands for, the same in both lists."""
    if not names:
        items = '<p class="st-note">Пока нет источников с достаточным числом решений.</p>'
    else:
        rows = []
        for name in names:
            source = by_name[name]
            ratio = source["useful"] / source["decided"]
            rows.append(
                "<li>"
                f'<span class="st-rank-name">{_source_link(source)}{_status_mark(source)}</span>'
                f'<span class="st-rank-share">{_share(source["useful"], source["decided"])}</span>'
                f'<span class="st-rank-of">{_n(source["useful"])} из {_n(source["decided"])}</span>'
                f'<span class="st-meter" aria-hidden="true"><span style="width:{100 * ratio / top:.1f}%"></span></span>'
                "</li>"
            )
        items = f'<ol class="st-rank">{"".join(rows)}</ol>'
    return (
        f'<div class="st-panel st-panel--half"><h4>{escape(title)}</h4>'
        f'<p class="st-note st-note--top">{escape(note)}</p>{items}</div>'
    )


def _rankings_html(stats: Mapping[str, Any], by_name: Mapping[str, Mapping[str, Any]]) -> str:
    minimum = stats["rules"]["min_decided"]
    # Both lists measure the same share, so their bars share one scale: the largest share shown in either.
    shown = [by_name[name] for name in (*stats["best"], *stats["worst"])]
    top = max((source["useful"] / source["decided"] for source in shown), default=0.0) or 1.0
    return (
        '<section aria-labelledby="st-h-rank">'
        '<h3 id="st-h-rank" class="st-h">Лучшие и худшие источники</h3>'
        f'<p class="st-note">По доле полезных книг среди книг с решением редактора. '
        f"В списках только источники, у которых не меньше {minimum} книг с решением: "
        "на меньшем числе доля ничего не значит.</p>"
        '<div class="st-pair">'
        + _ranking_html(
            "Больше всего полезных", "Среди всех источников, отключённые тоже.", stats["best"], by_name, top
        )
        + _ranking_html(
            "Меньше всего полезных",
            "Только источники, которые ещё собираются: активные и ежегодные.",
            stats["worst"],
            by_name,
            top,
        )
        + "</div></section>"
    )


def _legend_html() -> str:
    keys = (
        ("useful", "Полезные"),
        ("known", "Уже известно"),
        ("rejected", "Не подходит"),
        ("undecided", "Без решения"),
    )
    chips = "".join(
        f'<span class="st-key"><span class="st-chip st-chip--{key}" aria-hidden="true"></span>{label}</span>'
        for key, label in keys
    )
    return (
        f'<p class="st-legend">{chips}'
        '<span class="st-key"><span class="st-line-key" aria-hidden="true"></span>Доля полезных (правая шкала)</span></p>'
    )


def _charts_html(stats: Mapping[str, Any]) -> str:
    minimum = stats["rules"]["min_decided"]
    options = "".join(
        f'<option value="{escape(source["name"], quote=True)}">{escape(source["name"])}</option>'
        for source in sorted(stats["sources"], key=lambda s: str(s["name"]).casefold())
        if source["months"]
    )
    fallback = '<p class="st-note">График рисует скрипт страницы.</p>'
    scatter = (
        '<section class="st-panel" aria-labelledby="st-h-scatter">'
        '<h3 id="st-h-scatter">Объём и качество</h3>'
        '<p class="st-note">Каждая точка — источник: по горизонтали книги с решением редактора '
        "(шкала логарифмическая), по вертикали доля полезных среди них. "
        f"Пунктирные точки левее вертикальной линии — меньше {minimum} книг с решением, их доля пока ненадёжна. "
        "Подписаны лучшие источники и три источника с наибольшим числом решений; подпись пропущена, "
        "если ей негде встать. Источники без решений не показаны. "
        "Наведите на точку или перейдите к ней клавишей Tab.</p>"
        '<p class="st-legend">'
        '<span class="st-key"><svg class="st-dot-key" viewBox="0 0 14 14" aria-hidden="true">'
        '<circle class="st-dot" cx="7" cy="7" r="5"></circle></svg>Собирается</span>'
        '<span class="st-key"><svg class="st-dot-key" viewBox="0 0 14 14" aria-hidden="true">'
        '<circle class="st-dot st-dot--off" cx="7" cy="7" r="5"></circle></svg>Больше не собирается</span>'
        '<span class="st-key"><svg class="st-dot-key" viewBox="0 0 14 14" aria-hidden="true">'
        '<circle class="st-dot st-dot--weak" cx="7" cy="7" r="5"></circle></svg>'
        f"Меньше {minimum} книг с решением</span></p>"
        f'<div class="st-chart" id="st-scatter">{fallback}</div>'
        '<p class="st-readout" id="st-readout" aria-live="polite"></p>'
        "</section>"
    )
    backfill = stats.get("backfill_books", 0)
    dynamics = (
        '<section class="st-panel" aria-labelledby="st-h-dynamics">'
        '<h3 id="st-h-dynamics">Динамика по месяцам</h3>'
        '<div class="st-controls">'
        '<label for="st-source">Источник</label>'
        '<select id="st-source"><option value="">Все источники — каждая книга один раз</option>'
        f"{options}</select></div>"
        f"{_legend_html()}"
        f'<div class="st-chart" id="st-dynamics">{fallback}</div>'
        '<p class="st-note">Каждая книга стоит в месяце, когда она впервые появилась в AutoScout, '
        "и для всех источников вместе, и для отдельного источника. Если источник сообщил книгу позже "
        "другого источника, она стоит раньше его собственного сообщения: история не хранит, "
        "когда каждый источник впервые сообщил книгу. "
        f"Книги, загруженные из архивов ({_n(backfill)}), в динамику не входят: их даты — даты архива, "
        "а не сбора. Последний месяц ещё не закончился и отмечен звёздочкой.</p>"
        "</section>"
    )
    return scatter + dynamics


def _sparkline(source: Mapping[str, Any], months: Sequence[str]) -> str:
    trend = source.get("trend") or []
    top = max((received for received, _useful in trend), default=0)
    parts = []
    lines = []
    for index, (month, (received, useful)) in enumerate(zip(months, trend, strict=False)):
        x = index * 12
        lines.append(f"{_month_short(month)}: {received} книг, полезных {useful}")
        if not received:
            parts.append(f'<rect class="st-spark-base" x="{x}" y="21" width="10" height="1"></rect>')
            continue
        height = max(2.0, 20 * received / top)
        parts.append(
            f'<rect class="st-fill-undecided" x="{x}" y="{22 - height:.1f}" width="10" height="{height:.1f}"></rect>'
        )
        if useful:
            used = max(1.5, height * useful / received)
            parts.append(
                f'<rect class="st-fill-useful" x="{x}" y="{22 - used:.1f}" width="10" height="{used:.1f}"></rect>'
            )
    label = escape("; ".join(lines), quote=True)
    return (
        f'<svg class="st-spark" viewBox="0 0 70 22" width="70" height="22" role="img" aria-label="{label}">'
        f"<title>{label}</title>{''.join(parts)}</svg>"
    )


# The main table's columns: (key, header, sort type, full name for the header's tooltip).
# Type and country are a second line under the source name, so the table fits the page
# at desktop width; they are reached through the type filter, not by sorting.
_TABLE_COLUMNS = (
    ("name", "Источник", "text", "Источник; под названием — тип и страна"),
    ("status", "Статус", "text", "Активный, ежегодный, отключён или нет в портфеле"),
    ("books", "Книг", "num", "Получено книг"),
    ("decided", "Решено", "num", "Книг с решением редактора"),
    ("useful", "Полезн.", "num", "Полезные: «Интересно», «Наблюдать», «Нужен углублённый анализ»"),
    ("share", "Доля", "num", "Доля полезных среди книг с решением"),
    ("only_here", "Только здесь", "num", "Книги, которых не сообщил ни один другой источник"),
    ("already_known", "Уже изв.", "num", "Уже известно"),
    ("last_book", "Последняя", "text", "Последняя книга от источника"),
    ("trend", "Полгода", "num", "Книги за последние шесть месяцев, зелёным полезные"),
    ("verdict", "Вывод", "text", "Предложенное правило отключения (#1055)"),
)


def _header_cells(columns: Sequence[tuple[str, ...]], sortable: bool) -> str:
    cells = []
    for key, label, kind, *full in columns:
        align = ' class="st-num"' if kind == "num" else ""
        align += f' title="{escape(full[0], quote=True)}"' if full else ""
        if sortable:
            cells.append(
                f'<th scope="col"{align} data-type="{kind}" aria-sort="none">'
                f'<button type="button" class="st-sort" data-key="{key}">{escape(label)}'
                '<span class="st-ind" aria-hidden="true"></span></button></th>'
            )
        else:
            cells.append(f'<th scope="col"{align}>{escape(label)}</th>')
    return "".join(cells)


def _cell(value: Any, text: str, numeric: bool = False) -> str:
    align = ' class="st-num"' if numeric else ""
    return f'<td{align} data-v="{escape(str(value), quote=True)}">{text}</td>'


def _source_row(source: Mapping[str, Any], stats: Mapping[str, Any]) -> str:
    decided, useful = source["decided"], source["useful"]
    share_value = f"{useful / decided:.6f}" if decided else "-1"
    last = source.get("last_book") or ""
    verdict = source.get("verdict") or ""
    verdict_class = f" st-verdict st-verdict--{'meets' if verdict == 'meets rule' else 'close'}" if verdict else ""
    trend_total = sum(received for received, _useful in source.get("trend") or [])
    cells = (
        _cell(
            str(source["name"]).casefold(),
            f"{_source_link(source)}"
            f'<span class="st-sub">{escape(source["family_label"])} · {escape(source["country_label"])}</span>',
        ),
        _cell(source["status_label"], escape(source["status_label"])),
        _cell(source["books"], _n(source["books"]), True),
        _cell(decided, _n(decided), True),
        _cell(useful, _n(useful), True),
        _cell(share_value, _share(useful, decided), True),
        _cell(source["only_here"], _n(source["only_here"]), True),
        _cell(source["already_known"], _n(source["already_known"]), True),
        _cell(last, escape(short_russian_date(last, stats["run_date"])) if last else "—"),
        _cell(trend_total, _sparkline(source, stats["trend_months"]), True),
        f'<td data-v="{escape(source.get("verdict_label") or "", quote=True)}" class="{verdict_class.strip()}">'
        f"{escape(source.get('verdict_label') or '')}</td>",
    )
    return (
        f'<tr data-name="{escape(str(source["name"]).casefold(), quote=True)}" '
        f'data-family="{escape(source["family_label"], quote=True)}">{"".join(cells)}</tr>'
    )


def _table_html(stats: Mapping[str, Any]) -> str:
    sources = stats["sources"]
    families = sorted({source["family_label"] for source in sources})
    options = "".join(f'<option value="{escape(f, quote=True)}">{escape(f)}</option>' for f in families)
    rules = stats["rules"]
    rows = "".join(_source_row(source, stats) for source in sources)
    return (
        '<section class="st-panel" aria-labelledby="st-h-table">'
        '<h3 id="st-h-table">Все источники</h3>'
        '<div class="st-controls">'
        '<label for="st-q">Найти</label><input id="st-q" type="search" placeholder="Название источника">'
        f'<label for="st-type">Тип</label><select id="st-type"><option value="">Все типы</option>{options}</select>'
        '<span class="st-count" id="st-count" aria-live="polite"></span>'
        "</div>"
        '<div class="st-scroll"><table class="st-table st-table--wide" id="st-sources">'
        f"<thead><tr>{_header_cells(_TABLE_COLUMNS, True)}</tr></thead><tbody>{rows}</tbody></table></div>"
        '<p class="st-note">Нажмите на заголовок столбца, чтобы отсортировать; полное название столбца — в подсказке. '
        "Под названием источника — его тип и страна; по типу таблицу фильтрует поле «Тип». "
        "«Полгода» — книги источника за последние шесть месяцев, зелёным полезные. "
        f"«Вывод» — предложенное правило отключения (#1055): не меньше {rules['rule_min_decided']} "
        f"книг с решением и не больше {rules['rule_max_useful_percent']}{_NBSP}% полезных; "
        f"«близко» — не меньше {rules['near_min_decided']} и не больше {rules['near_max_useful_percent']}{_NBSP}%. "
        "Правило ещё не утверждено, ежегодные и отключённые источники вывода не получают.</p>"
        "</section>"
    )


def _group_table(title: str, heading: str, groups: Sequence[Mapping[str, Any]]) -> str:
    columns = (
        ("label", heading, "text"),
        ("sources", "Источников", "num"),
        ("books", "Книг", "num"),
        ("decided", "С решением", "num"),
        ("useful", "Полезные", "num"),
        ("share", "Доля", "num"),
    )
    rows = "".join(
        "<tr>"
        f"<td>{escape(group['label'])}</td>"
        f'<td class="st-num">{_n(group["sources"])}</td>'
        f'<td class="st-num">{_n(group["books"])}</td>'
        f'<td class="st-num">{_n(group["decided"])}</td>'
        f'<td class="st-num">{_n(group["useful"])}</td>'
        f'<td class="st-num">{_share(group["useful"], group["decided"])}</td>'
        "</tr>"
        for group in groups
    )
    return (
        f'<div class="st-panel st-panel--half"><h4>{escape(title)}</h4>'
        f'<div class="st-scroll"><table class="st-table"><thead><tr>{_header_cells(columns, False)}</tr></thead>'
        f"<tbody>{rows}</tbody></table></div></div>"
    )


def _groups_html(stats: Mapping[str, Any]) -> str:
    return (
        '<section aria-labelledby="st-h-groups">'
        '<h3 id="st-h-groups" class="st-h">По типу и по стране</h3>'
        '<p class="st-note">Книга считается в группе один раз, даже если её сообщили несколько источников группы.</p>'
        '<div class="st-pair">'
        + _group_table("По типу источника", "Тип", stats["by_family"])
        + _group_table("По стране источника", "Страна", stats["by_country"])
        + "</div></section>"
    )


def _method_html(stats: Mapping[str, Any]) -> str:
    rules = stats["rules"]
    without_source = stats.get("books_without_source", 0)
    paragraphs = (
        "Книги взяты из истории всех книг AutoScout, источники — из списка источников. "
        "Книга считается один раз у каждого источника, который её сообщил, поэтому сумма по источникам больше "
        "общего числа книг. В общих показателях и по типам и странам каждая книга считается один раз.",
        "С решением — книги, по которым редактор что-то решил. Полезные — «Интересно», «Наблюдать» и "
        "«Нужен углублённый анализ». «Уже известно» входит в число решённых, но полезной не считается. "
        "Доля — полезные, делённые на книги с решением; книги без решения в долю не входят.",
        "Каждая книга датируется днём, когда она впервые появилась в AutoScout, — и в общей динамике, "
        "и у каждого источника. Если источник сообщил книгу позже другого источника, у него она стоит "
        "раньше его собственного сообщения: история не хранит, когда каждый источник впервые сообщил книгу. "
        "Книги, загруженные из архивов, входят во все итоги, но не в динамику, не в тренд за полгода, "
        f"не в дату последней книги и не в сравнение за {rules['window_days']} дней.",
        f"В списки лучших и худших входят источники, у которых не меньше {rules['min_decided']} книг с решением. "
        "«Только здесь» — книги, которых не сообщил ни один другой источник. "
        "Статус: активный, ежегодный (премии), отключённый или нет в портфеле — источник есть в истории, "
        "но его нет в списке источников.",
    )
    extra = (
        f"<p>Книг без названного источника: {_n(without_source)}; они есть в общих показателях, но ни у одного источника.</p>"
        if without_source
        else ""
    )
    body = "".join(f"<p>{escape(text)}</p>" for text in paragraphs)
    return (
        '<section class="st-panel st-method" aria-labelledby="st-h-method">'
        f'<h3 id="st-h-method">Как считали</h3>{body}{extra}</section>'
    )


def _labelled_sources(stats: Mapping[str, Any]) -> list[str]:
    """The sources the scatter chart names: those with the most decided books, then the best list."""
    largest = sorted(stats["sources"], key=lambda source: (-source["decided"], source["name"]))
    names = [source["name"] for source in largest[:SCATTER_LABELLED_LARGEST]] + list(stats["best"])
    return list(dict.fromkeys(names))


def _chart_payload(stats: Mapping[str, Any]) -> str:
    payload = {
        "months": stats["months"],
        "monthNames": list(_MONTH_SHORT),
        "all": stats["all_months"],
        "minDecided": stats["rules"]["min_decided"],
        "sources": [
            {
                "name": source["name"],
                "decided": source["decided"],
                "useful": source["useful"],
                "books": source["books"],
                "ranked": source["ranked"],
                "collected": source["collected"],
                "months": source["months"],
            }
            for source in stats["sources"]
        ],
        "labelled": _labelled_sources(stats),
    }
    # A "</script>" in a source name must not end the data block.
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


def source_statistics_panel_html(stats: Mapping[str, Any]) -> str:
    """The content of the «Источники» tab panel, with its data block."""
    by_name = {source["name"]: source for source in stats["sources"]}
    return (
        '<div class="st">'
        + _overview_html(stats)
        + _rankings_html(stats, by_name)
        + _charts_html(stats)
        + _table_html(stats)
        + _groups_html(stats)
        + _method_html(stats)
        + f'<script type="application/json" id="{SOURCES_DATA_ID}">{_chart_payload(stats)}</script>'
        + "</div>"
    )


SOURCES_STYLE = """
.st {
  /* The editor-decision colours of the book cards (decision-1, -4, -3), and grey for no decision. */
  --st-useful: #146c3f; --st-known: #3d434a; --st-rejected: rgba(155, 28, 19, .32); --st-undecided: #c9cfd4;
}
.st-panel {
  background: var(--surface); border: 1px solid var(--line); border-radius: 8px;
  padding: 1rem 1.25rem; margin: 0 0 1.25rem; min-width: 0;
}
.st-panel h3, .st-h { font: 600 1.15rem/1.3 var(--serif); margin: 0 0 .6rem; }
.st-h { margin-top: .25rem; }
.st-panel h4 { font: 600 1rem/1.3 var(--serif); margin: 0 0 .6rem; }
.st-note { margin: .6rem 0 0; max-width: 80ch; color: var(--ink-2); font-size: .875rem; }
.st-h + .st-note { margin: -.2rem 0 .8rem; }
.st-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(13rem, 1fr)); gap: .75rem 1.5rem; }
.st-kpi { min-width: 0; border-left: 3px solid var(--line-2); padding-left: .8rem; }
.st-kpi-label { color: var(--ink-3); font-size: .85rem; }
.st-kpi-value { font: 600 1.6rem/1.25 var(--serif); font-variant-numeric: tabular-nums; }
.st-kpi-cmp { margin: .3rem 0 0; display: grid; gap: .1rem; font-size: .85rem; }
.st-kpi-cmp div { display: flex; justify-content: space-between; gap: .75rem; }
.st-kpi-cmp dt { color: var(--ink-3); }
.st-kpi-cmp dd { margin: 0; font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }
.st-of { color: var(--ink-3); font: 400 .8rem var(--sans); white-space: nowrap; }
.st-kpi-value .st-of { display: block; }
.st-pair { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 24rem), 1fr)); gap: 0 1.25rem; }
.st-rank { margin: 0; padding: 0; list-style: none; counter-reset: st-rank; }
.st-rank li {
  counter-increment: st-rank; display: grid; align-items: baseline; gap: .1rem .75rem;
  grid-template-columns: 1.4rem minmax(0, 1fr) auto auto; padding: .4rem 0; border-bottom: 1px solid var(--line-2);
}
.st-rank li:last-child { border-bottom: 0; }
.st-rank li::before { content: counter(st-rank); color: var(--ink-3); font-size: .85rem; font-variant-numeric: tabular-nums; }
.st-rank-name { min-width: 0; overflow-wrap: anywhere; font-size: .92rem; }
.st-rank-share { font-weight: 600; font-variant-numeric: tabular-nums; text-align: right; }
.st-rank-of { color: var(--ink-3); font-size: .85rem; font-variant-numeric: tabular-nums; text-align: right; white-space: nowrap; }
.st-meter { grid-column: 2 / -1; height: 4px; background: var(--line-2); border-radius: 2px; overflow: hidden; }
.st-meter > span { display: block; height: 100%; background: var(--st-useful); }
.st-controls { display: none; flex-wrap: wrap; align-items: center; gap: .5rem .75rem; margin: 0 0 .8rem; font-size: .9rem; }
.js .st-controls { display: flex; }
.st-controls label { color: var(--ink-2); }
.st-controls input, .st-controls select {
  font: inherit; color: var(--ink); background: var(--surface); max-width: 100%;
  border: 1px solid var(--line); border-radius: 6px; padding: .3rem .55rem;
}
.st-controls select#st-source { min-width: 0; flex: 1 1 18rem; }
.st-count { color: var(--ink-3); font-size: .85rem; font-variant-numeric: tabular-nums; }
.st-legend { display: flex; flex-wrap: wrap; gap: .3rem 1rem; margin: 0 0 .5rem; color: var(--ink-2); font-size: .85rem; }
.st-key { display: inline-flex; align-items: center; gap: .35rem; }
.st-chip { width: .8rem; height: .8rem; border-radius: 2px; display: inline-block; }
.st-chip--useful { background: var(--st-useful); }
.st-chip--known { background: var(--st-known); }
.st-chip--rejected { background: var(--st-rejected); }
.st-chip--undecided { background: var(--st-undecided); }
.st-line-key { width: 1.1rem; height: 0; border-top: 2px solid var(--teal-2); display: inline-block; }
.st-chart { overflow-x: auto; }
.st-chart svg { display: block; width: 100%; height: auto; min-width: 560px; font-family: var(--sans); }
.st-chart text { fill: var(--ink-3); font-size: 12px; font-variant-numeric: tabular-nums; }
.st-grid { stroke: var(--line-2); }
.st-axis { stroke: var(--line); }
.st-guide { stroke: var(--ink-3); stroke-dasharray: 4 4; }
.st-fill-useful { fill: var(--st-useful); }
.st-fill-known { fill: var(--st-known); }
.st-fill-rejected { fill: var(--st-rejected); }
.st-fill-undecided { fill: var(--st-undecided); }
.st-spark-base { fill: var(--line); }
.st-open { opacity: .45; }
.st-share-line { fill: none; stroke: var(--teal-2); stroke-width: 2; }
.st-share-dot { fill: var(--surface); stroke: var(--teal-2); stroke-width: 2; }
.st-dot { fill: var(--teal-2); fill-opacity: .8; stroke: var(--surface); stroke-width: 1.5; cursor: pointer; }
.st-dot--weak { fill: var(--surface); fill-opacity: 1; stroke: var(--ink-3); stroke-opacity: .55; stroke-dasharray: 2 2; }
.st-dot--off { fill: var(--surface); fill-opacity: 1; stroke: var(--teal-2); stroke-width: 2; }
.st-dot-key { width: 14px; height: 14px; flex: 0 0 auto; }
.st-chart text.st-label { fill: var(--ink-2); font-size: 12px; pointer-events: none; }
.st-dot:hover, .st-dot:focus, .st-dot.on { stroke: var(--teal); stroke-width: 3; stroke-opacity: 1; stroke-dasharray: none; outline: none; }
.st-readout { min-height: 1.5em; margin: .5rem 0 0; font-size: .9rem; font-variant-numeric: tabular-nums; }
.st-scroll { overflow-x: auto; border: 1px solid var(--line); border-radius: 8px; background: var(--surface); }
.st-table { width: 100%; border-collapse: collapse; font-size: .9rem; }
.st-table--wide { min-width: 0; }
.st-table th {
  text-align: left; font-size: .8rem; font-weight: 600; color: var(--ink-3); background: var(--soft);
  border-bottom: 1px solid var(--line-2); padding: .45rem .5rem; vertical-align: bottom; line-height: 1.25;
}
.st-table td { padding: .45rem .5rem; border-bottom: 1px solid var(--line-2); vertical-align: middle; }
.st-table--wide .st-num { width: 1%; }
.st-sub { display: block; color: var(--ink-3); font-size: .8rem; }
.st-mark { color: var(--ink-3); font-size: .8rem; white-space: nowrap; }
.st-note--top { margin: -.3rem 0 .4rem; }
.st-table tbody tr:last-child td { border-bottom: 0; }
.st-table tbody tr:hover { background: var(--soft); }
.st-table .st-num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.st-table td:first-child { min-width: 12rem; overflow-wrap: anywhere; }
.st-table a { text-decoration: none; }
.st-table a:hover { text-decoration: underline; }
.st-sort {
  font: inherit; color: inherit; background: none; border: 0; padding: 0; cursor: pointer;
  display: inline-flex; align-items: baseline; gap: .15rem; text-align: inherit;
}
.st-sort:hover, th[aria-sort="ascending"] .st-sort, th[aria-sort="descending"] .st-sort { color: var(--ink); }
.st-ind { font-size: .9em; width: .6em; }
.st-spark { display: inline-block; vertical-align: middle; }
.st-verdict--meets { color: #8a4b0f; font-weight: 600; }
.st-verdict--close { color: var(--ink-2); }
.st-method p { margin: 0 0 .6rem; max-width: 80ch; color: var(--ink-2); font-size: .9rem; }
.st-method p:last-child { margin-bottom: 0; }
@media (max-width: 1000px) {
  /* Only a narrow screen scrolls the table, inside its own frame. */
  .st-table--wide { min-width: 54rem; }
  .st-panel { padding: .75rem; }
  .st-kpi-value { font-size: 1.35rem; }
}
""".strip()


# Draws the two charts from the data block and makes the table sortable and
# searchable. View-only: it writes nothing back.
SOURCES_SCRIPT = """
(function () {
  var node = document.getElementById("source-stats-data");
  if (!node) return;
  var data = JSON.parse(node.textContent);
  var NS = "http://www.w3.org/2000/svg";
  var BUCKETS = ["useful", "known", "rejected", "undecided"];
  var NAMES = ["полезных", "уже известно", "не подходит", "без решения"];
  function int(n) { return String(n).replace(/\\B(?=(\\d{3})+(?!\\d))/g, "\\u00a0"); }
  function pct(u, d) { return d ? (100 * u / d).toFixed(1).replace(".", ",") + "\\u00a0%" : "\\u2014"; }
  function month(m) { return data.monthNames[parseInt(m.slice(5, 7), 10) - 1] + " " + m.slice(2, 4); }
  function el(parent, tag, attrs, text) {
    var e = document.createElementNS(NS, tag);
    for (var k in attrs) if (Object.prototype.hasOwnProperty.call(attrs, k)) e.setAttribute(k, attrs[k]);
    if (text !== undefined) e.textContent = text;
    if (parent) parent.appendChild(e);
    return e;
  }
  function svg(box, w, h, label) {
    box.textContent = "";
    return el(box, "svg", { viewBox: "0 0 " + w + " " + h, role: "img", "aria-label": label });
  }
  // The smallest "nice" top at or above max: whole-number steps of 1, 2, 2.5 or 5 times a power of ten,
  // two to six of them; on a tie, the count of steps nearest four.
  function niceScale(max) {
    max = Math.max(2, Math.ceil(max));
    var best = null;
    for (var mag = 1; mag <= max; mag *= 10) {
      [1, 2, 2.5, 5].forEach(function (f) {
        var step = f * mag, n = Math.ceil(max / step);
        if (step % 1 || n < 2 || n > 6) return;
        var top = n * step;
        if (!best || top < best.top || (top === best.top && Math.abs(n - 4) < Math.abs(best.n - 4))) best = { top: top, step: step, n: n };
      });
    }
    return best;
  }

  // Volume against quality: decided books (log scale) against the share useful.
  var scatterBox = document.getElementById("st-scatter"), readout = document.getElementById("st-readout");
  function drawScatter() {
    var points = data.sources.filter(function (s) { return s.decided > 0; });
    var W = 880, H = 340, L = 52, R = 20, T = 14, B = 40, iw = W - L - R, ih = H - T - B;
    var maxX = Math.max.apply(null, points.map(function (s) { return s.decided; }).concat([data.minDecided * 10]));
    var maxShare = Math.max.apply(null, points.map(function (s) { return s.useful / s.decided; }).concat([0.05]));
    var top = Math.min(1, Math.ceil(maxShare * 10 + 0.0001) / 10);
    var lx = function (v) { return L + iw * Math.log(v + 1) / Math.log(maxX + 1); };
    var ly = function (v) { return T + ih - ih * v / top; };
    var s = svg(scatterBox, W, H, "Источники: книги с решением и доля полезных");
    var i;
    for (i = 0; i <= 5; i++) {
      var v = top * i / 5, y = ly(v);
      el(s, "line", { x1: L, x2: W - R, y1: y, y2: y, "class": i ? "st-grid" : "st-axis" });
      el(s, "text", { x: L - 8, y: y + 4, "text-anchor": "end" }, Math.round(v * 100) + "%");
    }
    [1, 10, 100, 1000, 10000].forEach(function (t) {
      if (t > maxX) return;
      el(s, "text", { x: lx(t), y: H - B + 18, "text-anchor": "middle" }, int(t));
    });
    el(s, "text", { x: L + iw / 2, y: H - 4, "text-anchor": "middle" }, "книг с решением редактора");
    var gx = lx(data.minDecided);
    el(s, "line", { x1: gx, x2: gx, y1: T, y2: T + ih, "class": "st-guide" });
    el(s, "text", { x: gx + 6, y: T + 12 }, "мин. " + data.minDecided);
    // The weak points first, so a ranked source is never hidden under one.
    points.sort(function (a, b) { return (a.ranked - b.ranked) || (b.decided - a.decided); });
    // Sources with the same counts share one position: each mark is still drawn and reachable
    // by Tab, and hovering or focusing any of them names every source there.
    var at = {};
    points.forEach(function (p) {
      p.text = p.name + ": " + pct(p.useful, p.decided) + " полезных (" + int(p.useful) + " из " + int(p.decided) + " с решением, всего " + int(p.books) + ")" + (p.ranked ? "" : " — мало решений, доля ненадёжна") + (p.collected ? "" : " — больше не собирается");
      (at[p.decided + "/" + p.useful] = at[p.decided + "/" + p.useful] || []).push(p);
    });
    points.forEach(function (p) {
      var here = at[p.decided + "/" + p.useful];
      var others = here.filter(function (q) { return q !== p; });
      var text = others.length
        ? "В этой точке " + here.length + (here.length % 10 >= 2 && here.length % 10 <= 4 && (here.length % 100 < 12 || here.length % 100 > 14) ? " источника: " : " источников: ") + [p].concat(others).map(function (q) { return q.text; }).join("; ")
        : p.text;
      var kind = !p.ranked ? "st-dot st-dot--weak" : (p.collected ? "st-dot" : "st-dot st-dot--off");
      p.x = lx(p.decided);
      p.y = ly(p.useful / p.decided);
      var dot = el(s, "circle", { cx: p.x, cy: p.y, r: p.ranked ? 6 : 5, tabindex: "0", role: "img", "aria-label": text, "class": kind });
      el(dot, "title", {}, text);
      function show() {
        Array.prototype.forEach.call(s.querySelectorAll(".st-dot.on"), function (d) { d.classList.remove("on"); });
        dot.classList.add("on");
        readout.textContent = text;
      }
      dot.addEventListener("mouseenter", show);
      dot.addEventListener("focus", show);
    });
    label(s, points, { left: L, right: W - R, top: T, bottom: T + ih });
    readout.textContent = "Наведите на точку, чтобы увидеть источник.";
  }

  // Names the chosen sources beside their marks. Each label tries the right, the left, above and
  // below its mark, and is left out when every place overlaps a mark, another label or the edge.
  function label(s, points, area) {
    function hits(a, b) { return a.x1 < b.x2 && b.x1 < a.x2 && a.y1 < b.y2 && b.y1 < a.y2; }
    var taken = points.map(function (p) { return { x1: p.x - 7, x2: p.x + 7, y1: p.y - 7, y2: p.y + 7 }; });
    data.labelled.forEach(function (name) {
      var p = points.filter(function (q) { return q.name === name; })[0];
      if (!p) return;
      var words = name.length > 28 ? name.slice(0, 27) + "\u2026" : name;
      var t = el(s, "text", { "class": "st-label" }, words);
      var w = (t.getComputedTextLength && t.getComputedTextLength()) || words.length * 6.5, h = 13;
      var places = [
        [p.x + 10, p.y + 4, "start", p.x + 10, p.y - 9],
        [p.x - 10, p.y + 4, "end", p.x - 10 - w, p.y - 9],
        [p.x, p.y - 11, "middle", p.x - w / 2, p.y - 21],
        [p.x, p.y + 20, "middle", p.x - w / 2, p.y + 10]
      ];
      for (var i = 0; i < places.length; i++) {
        var c = places[i], box = { x1: c[3] - 2, x2: c[3] + w + 2, y1: c[4], y2: c[4] + h };
        if (box.x1 < area.left || box.x2 > area.right || box.y1 < area.top || box.y2 > area.bottom) continue;
        if (taken.some(function (b) { return hits(b, box); })) continue;
        t.setAttribute("x", c[0]);
        t.setAttribute("y", c[1]);
        t.setAttribute("text-anchor", c[2]);
        taken.push(box);
        return;
      }
      s.removeChild(t);
    });
  }

  // Dynamics: books per month stacked by decision, and the share useful on its own scale.
  var dynBox = document.getElementById("st-dynamics"), picker = document.getElementById("st-source");
  function series(name) {
    if (!name) return data.all;
    for (var i = 0; i < data.sources.length; i++) if (data.sources[i].name === name) return data.sources[i].months;
    return {};
  }
  function drawDynamics() {
    var values = series(picker.value), months = data.months.slice();
    while (months.length > 1 && !values[months[0]]) months.shift();
    var W = 880, H = 320, L = 48, R = 56, T = 14, B = 44, iw = W - L - R, ih = H - T - B;
    var totals = months.map(function (m) { var v = values[m] || [0, 0, 0, 0]; return v[0] + v[1] + v[2] + v[3]; });
    var scale = niceScale(Math.max.apply(null, totals.concat([1]))), top = scale.top, n = scale.n;
    var shares = months.map(function (m) { var v = values[m] || [0, 0, 0, 0], d = v[0] + v[1] + v[2]; return d ? v[0] / d : null; });
    // The share's own scale shares the count's grid lines: a whole percent at each of them.
    var maxShare = Math.max.apply(null, shares.map(function (x) { return x || 0; }));
    var shareTop = Math.min(1, Math.max(1, Math.ceil(maxShare * 100 / n - 0.0001)) * n / 100);
    var s = svg(dynBox, W, H, "Книги по месяцам по решениям редактора и доля полезных");
    var i;
    for (i = 0; i <= n; i++) {
      var y = T + ih - ih * i / n;
      el(s, "line", { x1: L, x2: W - R, y1: y, y2: y, "class": i ? "st-grid" : "st-axis" });
      el(s, "text", { x: L - 8, y: y + 4, "text-anchor": "end" }, int(scale.step * i));
      el(s, "text", { x: W - R + 8, y: y + 4 }, Math.round(shareTop * 100 * i / n) + "%");
    }
    el(s, "text", { x: L - 8, y: H - 4, "text-anchor": "end" }, "книг");
    el(s, "text", { x: W - R + 8, y: H - 4 }, "доля");
    var slot = iw / Math.max(months.length, 1), bw = Math.min(36, slot * 0.6), points = [];
    months.forEach(function (m, idx) {
      var v = values[m] || [0, 0, 0, 0], x = L + slot * idx + (slot - bw) / 2, y = T + ih, last = idx === months.length - 1;
      var g = el(s, "g", { "class": last ? "st-open" : "" });
      var d = v[0] + v[1] + v[2];
      var tip = month(m) + (last ? " (месяц не закончился)" : "") + ": " + int(totals[idx]) + " книг — " +
        v.map(function (n, b) { return NAMES[b] + " " + int(n); }).join(", ") + "; доля полезных " + pct(v[0], d);
      el(g, "title", {}, tip);
      for (var b = 0; b < 4; b++) {
        var h = ih * v[b] / top;
        if (!h) continue;
        y -= h;
        el(g, "rect", { x: x, y: y, width: bw, height: h, "class": "st-fill-" + BUCKETS[b] });
      }
      el(s, "text", { x: x + bw / 2, y: T + ih + 18, "text-anchor": "middle" }, month(m) + (last ? "*" : ""));
      // A month without a decision has no share: null breaks the line there.
      points.push(shares[idx] === null ? null : [x + bw / 2, T + ih - ih * shares[idx] / shareTop, tip]);
    });
    // One segment per run of months with a share, never joined across a gap; a lone month stays a dot.
    var d = "", start = true;
    points.forEach(function (p) {
      if (!p) { start = true; return; }
      d += (start ? "M" : " L") + p[0].toFixed(1) + " " + p[1].toFixed(1);
      start = false;
    });
    if (d) el(s, "path", { d: d, "class": "st-share-line" });
    points.forEach(function (p) { if (p) el(el(s, "circle", { cx: p[0], cy: p[1], r: 3.5, "class": "st-share-dot" }), "title", {}, p[2]); });
  }

  // The table: sort by any column, search by name, filter by type.
  var table = document.getElementById("st-sources"), query = document.getElementById("st-q");
  var kind = document.getElementById("st-type"), count = document.getElementById("st-count");
  var rows = Array.prototype.slice.call(table.tBodies[0].rows), heads = Array.prototype.slice.call(table.tHead.rows[0].cells);
  var sorted = { col: -1, dir: 1 };
  function sortBy(col) {
    var numeric = heads[col].dataset.type === "num";
    sorted.dir = sorted.col === col ? -sorted.dir : (numeric ? -1 : 1);
    sorted.col = col;
    rows.sort(function (a, b) {
      var x = a.cells[col].dataset.v, y = b.cells[col].dataset.v;
      var c = numeric ? (parseFloat(x) || 0) - (parseFloat(y) || 0) : x.localeCompare(y, "ru");
      return sorted.dir * c || a.cells[0].dataset.v.localeCompare(b.cells[0].dataset.v, "ru");
    });
    rows.forEach(function (r) { table.tBodies[0].appendChild(r); });
    heads.forEach(function (h, i) {
      h.setAttribute("aria-sort", i === col ? (sorted.dir > 0 ? "ascending" : "descending") : "none");
      h.querySelector(".st-ind").textContent = i === col ? (sorted.dir > 0 ? "\\u25B2" : "\\u25BC") : "";
    });
  }
  heads.forEach(function (h, i) { h.querySelector(".st-sort").addEventListener("click", function () { sortBy(i); }); });
  function filter() {
    var q = query.value.trim().toLocaleLowerCase("ru"), k = kind.value, shown = 0;
    rows.forEach(function (r) {
      var on = (!k || r.dataset.family === k) && r.dataset.name.indexOf(q) !== -1;
      r.hidden = !on;
      shown += on;
    });
    count.textContent = "Показано " + shown + " из " + rows.length;
  }
  query.addEventListener("input", filter);
  kind.addEventListener("change", filter);
  picker.addEventListener("change", drawDynamics);
  filter();
  drawScatter();
  drawDynamics();
})();
""".strip()

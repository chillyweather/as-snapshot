# Source statistics on the review page (#1296)

The review page carries a tab «Источники» after «Сделки и права».
It shows which sources bring books the editor finds useful: where we stand against the previous 28 days, the best and worst sources, volume against quality, the monthly dynamics, a sortable table of every source, and the same figures by source type and by country.

## Where it comes from

The tab is part of `weekly-review.html`.
Every render rebuilds it from Candidate History and the configured portfolio: each weekly run and each feedback rerender.
No command, timer or unit refreshes it, and none is needed: every address that serves the review shows it.
A render without a configuration, or with one that names no source, leaves the tab out.

On a request to read or explain the source statistics («Какие источники лучшие?», «Покажи статистику источников»), point the editor to the «Источники» tab of the review and read the figures from it.
Answer in Russian, with the counts beside every share (for example «5 из 36»).

## Counting

The counting rules are those of the source yield report (#1055) in `autoscout/source_yield_report.py`; the tab's own values are named constants in `autoscout/source_statistics.py`.
Quote the thresholds from those modules or from the tab, never from memory.

- A book counts once for each source that reported it, including the sources of earlier runs; in the overall figures and in each type and country group it counts once.
- Decided means the book has an editor status. Useful means «Интересно», «Наблюдать» or «Нужен углублённый анализ»; «Уже известно» is decided but not useful.
- A source's share is useful divided by decided. The best and worst lists rank only sources with at least the minimum of decided books; the worst list ranks only sources still collected (active and annual), the best list every source.
- The verdict column is the proposed #1055 retirement rule, which the editor has not approved; annual and retired sources get no verdict.

## Dating and its limit

Every book is dated by its `first_seen_date`, the day it first appeared in AutoScout, for all sources together and for each source alike.
The history does not keep the day each source first reported a book, and `source_check_date` cannot stand in for it: a run replaces a book's evidence, so the check date moves with every later report.
For a source that reported a book later than another source did, the book therefore stands in a month earlier than this source's own report.
Say so when a question turns on when a source delivered.

Books imported from archives (`archive_backfill`) count in every total but are left out of everything dated: the monthly dynamics, the six-month trend, the last book date and the 28-day comparison.
A book first seen after the run date is left out of everything dated as well.
The last month of the dynamics is incomplete and marked so.

## What it decides

Nothing.
The tab is read-only: it writes no state and retires, pauses or reorders no source.
Retiring a source stays the operator's and the editor's decision; the tab only shows the figures they decide from.

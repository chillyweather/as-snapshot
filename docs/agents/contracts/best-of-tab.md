# The review tab «Лучшее за <год>» (#1305)

The review page carries a tab «Лучшее за <год>» after «Наблюдать».
It shows the books without an editor decision that a best-of Year-End List names: a source with `list_kind: best-of` (#1304).

## What it shows

The year is the latest year of a best-of list among the books of «Все»; it reads «Лучшее за 2026» now.
`anticipated` lists and the best-of lists of earlier years do not count, and one list of that year is enough.
Rights-only cards of «Сделки и права» are not books of «Все»: they never appear in the tab and never set its year.

It is one table ordered by the number of the book's lists of that year, most-listed first; books on as many lists keep the order of «Все».
The «Списков» column, in place of «Добавлено», shows that number.
The «Источник» column names the lists as plain text, by their short names, with the full names in the tooltip.
The line under the heading reads «В списках N книг: по M решение уже принято, здесь остальные K»: N books are on a list of that year, M of them have a decision, and K is the tab's count.

The rules live in `autoscout/best_of_tab.py`; quote them from there or from the tab, never from memory.

## What never appears

- A book with an editor decision (rejected, known, interested, watched or any other), however many lists name it.
- A book the review hides: by an active Hard Rule, a retired source, a decision on another edition, or a hidden source category. Such a book is in no tab.

A watched book that a Year-End List names for the first time earns a Material Change and goes to «Обновлённые», not to this tab.

With no undecided book on a list of that year the page has no such tab: it is seasonal.
The Markdown review has no counterpart.

## Answering the editor

On a question about the tab («Что во вкладке «Лучшее за 2026»?», «Почему книга в лучшем за год?»), point the editor to the tab of the review and read the answer from it: the lists that name the book are in its «Источник» column and their count in «Списков».
If a book she expects is missing, say why from the rules above: it has a decision, the review hides it, or no best-of list of that year names it.
Answer in Russian, following the normal editor output contract: no local paths, file or field names, or other internals.

## What it decides

Nothing.
The tab is read-only: it writes no state and changes no decision.
A decision on a book in the tab follows the editor-feedback protocol as anywhere else in the review.

# Page categories of a source (#1205)

Part of the [operator workflow](../current-weekly-operator-workflow.md).

## Collecting only some categories

A source whose page lists several categories side by side can declare `page_category_allowlist`, the exact headings whose books it collects.
It is for agent extraction without a contract family; the configuration loader refuses anything else and any malformed list.
It also refuses the declaration beside `fixture_candidates`, `collector_mentions`, `recorded_mentions_file` or `recorded_mentions_files`, whose mentions are collected without a captured page; collection fails such a source as `page_category_declaration_unusable`.
After extraction, code reads the captured page and keeps a book only when one row under a declared heading states its title and its author; that heading becomes its `candidate_category`, whatever the extractor wrote.
The title and the author must be the first two things the row states, in either order, with nothing but a "by" or a translator credit before or between them; an entry that gives the publisher as the title or the author is `page_category_row_not_found` and never takes the row of the real book.
A heading or bold label inside a section that states no book of its own ends what stands before it, and so does a hidden one at any level; hidden text is never evidence.
A heading deeper than the heading of the row before it ends the section, and a row without a heading after one with a heading is not read, whether the headings are bare, wrapped or in list items.
An entry takes a row of the category its own label names before any entry takes another row, so a second entry of one book is dropped rather than given the row of a well-labelled one.
The check runs wherever an extraction becomes mentions: collection, replay, resume and model qualification.

- A declared heading that is not on the page fails the source as `page_category_heading_missing`, at capture and again at collection; feasibility refuses the page with the same reason.
- Feasibility accepts a page only when at least one linked entry stands under a declared heading, wherever on the page it is; a page whose only linked entries stand under undeclared headings is refused as `unlinked_entries`. The samples it shows are all from declared headings.
- An extraction none of whose entries stands under a declared heading fails as `page_category_no_grounded_entry`.
- `drop_reasons` names each drop: `page_category_not_declared` (a book of another category), `page_category_row_already_kept` (a second entry for a kept row), or `page_category_row_not_found` (no row of the page states this title and author).
- The first two are correct outcomes and count against neither the 80% rule nor the row-count warnings. The third is a lost row and counts as one.
- A book the page lists only under undeclared categories counts neither way, at the artifact gate as at collection: kept or refused, it neither sinks the list nor makes up for a lost declared row. When it is refused for another reason, such as an evidence URL the page does not have, its drop reason is still `page_category_not_declared`. A declared row, or one no category states, is validated and counted in full.
- `debug_metadata.page_category` holds the rows the page has under the declared headings, the books kept and the drops per reason. An empty extraction of a page with such rows is refused as `unexpected_empty_extraction`.
- On a not-due night the carried list has no page to check, so a carried book is kept when its stored category is a declared heading.

## Hiding the stored cards of the others

A source can declare `hidden_card_categories`, stored `candidate_category` values matched exactly, and `hidden_card_exceptions`, the books that stay (`title` and `author`, matched without regard to case, accents and punctuation).
The review leaves out a card under one of those categories when that source alone ever reported the book; a card of any other source stays, as does one she marked «Интересно», «Наблюдать» or «Нужен анализ».
The review header counts these cards as «из рубрик, которые источник больше не собирает», and `hidden-from-review.json` lists each with `hidden_by: source_category`.
Nothing is written to Candidate History, so removing the declaration brings the cards back on the next render.

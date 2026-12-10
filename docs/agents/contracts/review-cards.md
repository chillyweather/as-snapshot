# Review cards for a remote client (Issue #1198)

To read the cards of the latest rendered review, use:

```
./scripts/review-cards [--id <ID> | --number <n> | --search <text>] [--since YYYY-MM-DD] [--undecided] [--page-size <n>] [--cursor <c>]
```

The command is read-only: it answers from the review cards snapshot that `render-review` writes, opens no State Store, takes no lock, writes nothing and needs no elevated permission.
It may run while a weekly run is in progress.
A page holds at most 20 cards; follow `next_cursor` for the next page of the same query.
A card holds only what the editor sees on the HTML card, nothing more.
Ourhouse's catalogue in Housedb (#1240) is in `ourhouse_catalogue` (the «В каталоге [издательство]» line: a book the group already has, with its Russian title, publisher and status, or an author of the same name in its catalogue, with up to three Russian titles) and `ourhouse_catalogue_mark` («Уже в [издательство]» for a book), `""` when there is no such line; a snapshot written before the fields existed answers them as `""` until the next render.
Ourhouse's rights request (#1241) is in `ourhouse_rights_request` (the «Заявка в [издательство]» line: Housedb's status and its dates) and `ourhouse_rights_request_mark` (the short mark of a few statuses); a request's notes and links are never in a card.
The Amazon List Mark (#1323) is in `amazon_lists`, the lines of the «Бестселлеры Amazon» detail, one a marketplace («Amazon.com: 4,6 · 12 345 оценок · № 32 в Biographies & Memoirs, 8 июля»), `[]` for a book without a mark; a snapshot written before the field existed answers it as `[]` until the next render.
The source line (#1204) is in `source`: its `url` is the book's own page on the source when the record stores one (a data file, `.csv`, `.json` or `.xml`, never is), otherwise the page the source was read from, and `is_list_page` is `true` when that page shows many books (the HTML card adds «(страница списка)»): the source names it for two or more titles among the stored and excluded books, or it is a configured list URL; a page the source names for this book alone is not called a list. A Publishers Marketplace deal keeps the deals page, unmarked. A snapshot written before the field existed has no `is_list_page` until the next render.
How the book's rights holder has answered Ourhouse (#1257) is in `rights_holder_record` (the «Правообладатель и [издательство]» line: the holder group's request counts by Housedb status with the month of the latest request in each, the editor's notes for the group and the date of the Housedb data), `""` when the card has no such line; a snapshot written before the field existed answers it as `""` until the next render.
`--id` takes a full Candidate ID or the short ID the review prints on the card; any other part of an ID is `not_found`.
`--number` takes the book number the review shows in `#` (#1246), the number the editor dictates; a number a merge set aside returns the surviving card with `redirected_from_number`, and a number the review does not show is `not_found`. A card's `number` is that book number, `null` for a book without one, never its place in the review.
`--since` takes the `marker` of an earlier answer and returns the cards added on or after that day, so the marker's day comes back; add `--undecided` to leave out the cards already decided.

What an answer means and what to do:

- `stale: true`: the cards describe an earlier render than the review on this machine (`stale_reason` says why). Use them, say they may be out of date, and render the review or wait for the next render.
- Exit 4, `review_cards_missing`, `review_cards_unreadable` or `review_cards_schema_unknown`: no usable snapshot on this machine. Render the review (`render-review`) or wait for the next render.
- Exit 2, `cursor_stale`: the review was rendered again; ask for the first page again.
- Exit 2, any other `reason_code` (`since_invalid`, `search_has_no_words`, `page_size_invalid`, `id_with_other_criteria`, `cursor_invalid`): correct the query.

Never query the State Store, Candidate History or the review files instead of the snapshot to fill a gap.
The fields and reason codes are in `docs/cli-reference.md`, "Review cards for a remote client".

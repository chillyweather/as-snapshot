# Amazon Best Sellers lists pre-collection step (#1319, #1320, #1321)

The pass reads the amazon.com Best Sellers list of each nonfiction category in `configs/amazon-best-sellers.json` and stores a dated snapshot of each in the Amazon list history.
The configuration names each list by list identifier, marketplace, Amazon category number, display name, the heading its page shows (category 2 is headed «Best Sellers in Biographies» while the menu calls it «Biographies & Memoirs») and the weekday it is read; the page address, the 90-second pause, the timeout, the 15-minute time allowance of a pass, the number of lists a pass, the cap of four requests a pass and the request headers are configuration values too; a pause below the `amazon` Host Policy entry's 90 seconds, a cap above its four, or a site outside that one entry is refused (`amazon_config_invalid`).
Only `amazon.com` is configured; a list on a marketplace whose page rules the code does not have fails as `amazon_marketplace_unsupported` and is not requested.

A list is two pages: page 1 embeds the identifier and rank of positions 1 to 50 and sends cards (title, primary author, star rating, number of ratings) for 1 to 30; page 2 does the same for 51 to 100 and 51 to 80.
The snapshot stores the identifier and rank of every position and the card of every position that has one; a card without a rating stores no rating, and a position without a card says so.
An identifier that is a valid ISBN-10 is a print book, stored with its ISBN-13; any other identifier is a Kindle or audio item with no ISBN.
A list is stored only when both pages pass every check (no refusal, the configured heading, the contiguous ranks of the page, one card for each of its first 30 positions with the embedded identifier at its rank, a card grid that closes) and no identifier holds two of its positions; otherwise it fails with a reason code and nothing of it is stored.
A category that ends on page 1 (fewer than 50 ranks and no link to page 2) is stored without a page 2; a short page 1 that still links to page 2, on the `/zgbs/` or the `/gp/bestsellers/` route, fails as `amazon_rank_gap`.
The list can reshuffle in the 90 seconds between its pages; a book on both pages fails the list as `amazon_list_shifted`.

**Schedule.** Each list is read once a week, on its weekday: History and Science & Math on Tuesday; Business & Money and Biographies & Memoirs on Wednesday; Politics & Social Sciences and Health, Fitness & Dieting on Thursday; Self-Help and Medical Books on Friday; Religion & Spirituality and Computers & Technology on Saturday.
A list's due date is the newest date on or before today that falls on its weekday, and a list is missing when the history has no snapshot since then.
On the run server a timer starts `./scripts/collect-amazon-lists --scheduled` at 00:40 Asia/Jerusalem from Tuesday to Saturday, 20 minutes before the scan (#1325; its install steps and how to read its first week are in [the run server](run-server.md#the-nightly-timers-on-the-run-server-1057)); elsewhere, and to catch up, the pass is manual:

```bash
./scripts/collect-amazon-lists
./scripts/collect-amazon-lists --list history
./scripts/collect-amazon-lists --scheduled
```

The manual form reads the missing lists, oldest due date first, at most two a pass; `--list` narrows it to the named lists, still only missing ones.
It runs whenever asked, so a manual pass after a failed night catches up that night's lists.
The scheduled form reads only the missing lists of today's weekday (the run server's local date).
It makes no request, prints one Russian line and exits 0 on Sunday and Monday, on a date a pass already started (finished, failed or still running), while another pass runs, and on code that has not passed `./scripts/check` on the server (the code gate).
A scheduled pass that fails prints the stage `amazon-lists-precollection` and its reason code for the journal and sends nothing.
Requests go one at a time with a 90-second pause between them, a browser User-Agent and `Accept-Language` header (ADR 0026), no cookies, no proxy (one set in the environment is ignored), and no redirect, through the Web Door under the one `amazon` Host Policy entry for every Amazon site (#1390): a pass's first request also waits until 90 seconds after any other Amazon request of any process on the machine, a running night's included (#1391), and a request the door refuses ends the pass as `amazon_web_door_refused`, never retried, the report naming `web_door_reason_code` and `host_policy_entry`.
Run it on the run server only: on any other machine the door refuses every Amazon request before any connection (`amazon_web_door_refused`, `web_door_reason_code` `run_server_only`); if this machine is the run server and its role is not recorded yet, run `AUTOSCOUT_MACHINE_ROLE=run-server ./scripts/collect-amazon-lists` ([the Web Door](web-door.md)).

**One pass at a time.** The pass holds the operating system's lock on `pass.lock` beside the history file's real location (beside the file a linked `history.sqlite3` points to) for its whole duration.
A `pass.lock` that is a symbolic link is refused: the pass makes no request and reports `amazon_history_unusable`.
The lock is taken before the history file is opened, so a pass started while another writes the history never waits on the file.
A manual pass started while one runs makes no request, reports `amazon_pass_in_progress` and exits 2.
The lock goes with the process, so a pass that died leaves none behind; never delete the file to get a pass through.

**Retry and time allowance.** A page that got a 5xx, no answer or a cut-off body is requested once more after the pause, once a pass at most; a second failure fails that list alone.
A refusal, another status, a redirect or a page that fails a check is never retried.
The 15 minutes bound the requests, not the storing: when the next pause or request would go past them, the pass stops; a list whose pages were all read is still stored, and every selected list not yet read (one read in part included) is recorded as `amazon_time_budget`; a retry there is no time for is not sent, the list fails as `amazon_time_budget`, and the retry count stays 0.
Each request's timeout is 30 seconds or the time left, whichever is shorter, but at least a second.
A request still running a few seconds after that deadline is given up, and since its connection may still be open to Amazon it ends the pass: it is never retried, no further request is made, and every list not yet read fails as `amazon_request_abandoned`.
The bytes it received before then are kept as its raw page and checked for a refusal; a refusal there ends the pass as `amazon_refused` instead.

**Request cap.** A pass sends at most four requests, the retry included (`max_requests_per_pass`), in every form: scheduled, manual, with or without `--list`; Amazon refused the fifth request in a row from the home address on 2026-12-04.
Two lists of two pages fill the four, so the retry is sent only when a request is left, as after a list that ended on page 1; a transient failure whose retry no longer fits is not retried and keeps its own reason code.
When the next page would be the fifth request, the pass stops like at the time allowance: a list whose pages were all read is still stored, and every selected list not yet read fails as `amazon_request_cap`.

**Refusal.** Amazon answers a refused request with HTTP 200 and a small bot-check page (a form to `/errors_page/validateCaptcha` and the comment "To discuss automated access to Amazon data").
On that page, or any other refusal shape (a small non-blank page without the embedded list counts, whatever its status and even when cut short; a compressed one cut short is checked on the text it decoded to so far, and an answer the connection broke off, that ran past its deadline or that was given up on the bytes that did arrive), the pass makes no further request, fails every list not yet read as `amazon_refused` and ends.
The words "automated access" in a book's title are no refusal, and a complete empty answer fails its own list as `amazon_malformed`.
Do not run it again to get through; the next pass is the next night's, or a manual one on a later day.
The same holds for any request an agent sends to an Amazon site by hand: 60 to 90 seconds apart, counted across all national Amazon sites and all threads together, never while a pass runs, and none after a refusal (ADR 0026).

**The history.** One SQLite file, `history.sqlite3`, in `AUTOSCOUT_AMAZON_LISTS_DIR`, by default `~/.local/share/autoscout/amazon-lists/`.
A directory inside the checkout or the review page's served directory is refused, and so is a path that reaches either through a symbolic link or runs through a link inside either.
A history that cannot be resolved (a symbolic link loop), created, opened or read stops the pass before any request (`amazon_history_unusable`); one that fails while a list is stored fails that list alone.
It is outside the State Store and outside Git, and it cannot be rebuilt: losing it loses the history, and the next pass starts a new one.
Snapshots are append-only; a list has at most one snapshot a date.
A history written before #1320 (schema version 1) is given the pass record in place, its snapshots kept; a file of an unknown version stops the pass (`amazon_history_schema`).

**One book.** The history answers what its lists say about one print book, looked up by ISBN-13 or ISBN-10 (`AmazonListHistory.book`, #1321); the weekly stage reads it (#1322, below).
The answer is per marketplace: for each list whose newest snapshot holds the book, its rank, its rank in the list's snapshot before that, the first date the list held it and how many snapshots did; the rating and number of ratings from the newest card of that marketplace, with that card's date (a position without a card keeps an earlier card's rating and date; of several cards on one date, the snapshot captured last gives it, then the first list by `list_id`, then the best rank); and the last date any list of that marketplace held it.
A rating is never taken from another marketplace, a week without a snapshot is never filled, and nothing is stored a second time; nothing prunes the history, so a snapshot two years old is still answered.

**The weekly stage (#1322).** The weekly run's offline stage `amazon-lists`, after every completion stage and before the review, opens the history read-only and looks every undecided Scouting Candidate that carries an ISBN-13 or ISBN-10 of its own up by that ISBN; original-edition ISBNs are not used.
It makes no request and never starts or waits for a pass: each list answers from its newest snapshot, whatever its date, so a book collected after its list's night gets that night's position in the same run.
A found book gets the Amazon List Mark `amazon_lists` in Candidate History (see the glossary): one entry a marketplace, updated when the book is in a newest snapshot of that marketplace and otherwise kept as it was, dates included; a book without an ISBN or on no list gets none, and no mark is erased.
The update goes list by list and never moves the mark backwards: a list's position is replaced by a position not older than it, and removed only when that list has a newer snapshot without the book; a list the history no longer holds, or holds only with older snapshots (a rebuilt or restored history), keeps its position. An older rating never replaces a newer one, a newer card without a rating keeps the stored rating, count and date, and `last_seen` never moves backwards.
All reads of one stage are one read transaction of the history, so a pass writing meanwhile lands before or after them, never between.
The entry's identifier is the one at the book's best rank of that marketplace; each position keeps its own.
It writes `amazon-lists.json` in the run directory: the configured lists with a snapshot since their due date, the missing ones with their due date, last good snapshot and reason code (the code of the pass that failed it since then, else `amazon_list_not_read`), each named with its marketplace, the lists due on the run's date (`due_today`), then candidates checked, with an ISBN and found, marks set and changed, and for each marketplace the candidates found and the positions of its lists' newest snapshots by kind (`print`, `other`). Never a title.
No outcome stops the run: only a path where nothing exists is `skipped` with `amazon_history_missing`, creating nothing; `amazon_history_schema`, `amazon_history_location_refused` and `amazon_history_unusable` (also a directory at the path, a directory that refuses access, or a history another process holds locked: the stage never waits) are reported the same way, and a missing list is a caveat, never a stop.
A skipped stage leaves Candidate History as it is and still puts the marks it holds on the snapshot rows.
The report lock is taken only around the write; held by another writer, the stage is `skipped` with `weekly_report_transaction_in_progress` and writes nothing.
Nothing reads the mark for order, tabs, visibility, priority or scores (ADR 0026).
A list missing since its due date, a pass still running or a history that cannot be read (missing included) names «Amazon Best Sellers» among the completion's source problems, by name only (#1324): failed when the run's date had a collection that failed, otherwise skipped. Only a date with lists due counts as an attempt for the failure streaks, so the days without a pass keep the count; it counts on its own, collected when every list due that date is current even while an earlier date's list is still missing. A list configuration that cannot be read fails every date, also when the history cannot be read either.

**On the review (#1323).** The card shows the mark in the plain detail line «Бестселлеры Amazon», one line a marketplace entry in the mark's order, starting with the site's name as the entry names it: «Amazon.com: 4,6 · 12 345 оценок · № 32 в Biographies & Memoirs, 8 июля».
The rating has a decimal comma and the count a no-break space between thousands, whatever the site; each position carries its snapshot's date, and the rating's date is added in brackets only when it is none of the dates the line shows.
An entry on no list of its site any more ends «в списках бестселлеров до <last_seen>»; a missing rating or count is left out. The same lines are in the Markdown review's «Бестселлеры Amazon» column (joined with `<br>`), in the editor CSV's `Amazon lists` column (one cell, newline-joined) and in the review cards' `amazon_lists`; the column appears only when a book in the review has a mark, and an unmarked book's card is unchanged. No chip, stripe or colour.

**The pass record.** The history also records each pass that selects a list, as it starts: its date, whether the timer started it, then for each list stored or failed with its reason code, and its end.
It answers whether a pass started on a date, the last pass and whether it ended, the outcomes of a date's pass, the reason codes every pass of a date failed lists with, and for each list its last outcome, last failure and the date of its last good snapshot.
The morning report has one line on the night's pass on a night with lists due: stored, partly failed or failed (each unsaved list with its reason code and the manual pass to catch up, `./scripts/collect-amazon-lists --list <id>` for each list of the night among them; after a refusal in any pass of that date, «Amazon отказал; сегодня вручную не повторять.» instead), started and not finished, or not run (#1324); a list of the night the ended pass recorded nothing for, without a snapshot dated that night, counts as not saved. `./scripts/doctor` shows the last pass and each list's last good snapshot and last failure, and names a missing history file as information, never as a finding.

**Raw pages.** Every page body the pass received, refusals, failed pages and the bytes of a request given up included, is kept under `raw/<date>/<marketplace>/` beside the history file's real location (with the lock, so a linked `history.sqlite3` and its real path share one `raw/`) (`<list>-p1-pass<id>.html`, `<list>-p2-pass<id>.html`, `-retry` after the pass identifier for the retried page), outside Git; the pass identifier keeps a later pass on the same date from replacing an earlier one's pages.
A body that decodes to no text is kept as the bytes that arrived; a date or marketplace folder linked into the checkout or the review page, or a link at a page's name, is not written through.
Each pass removes the date folders more than seven days older than its date (an old linked one loses the link, never its target); a raw page that cannot be written never fails the pass.

The pass prints counts only: lists requested, stored, failed by reason code, not due, left for the next pass, positions stored, cards stored, print positions, the retry used, raw pages written and not written, whether the pass record is complete, and each failed list with its reason code.
It exits 0 when a list was stored or none was missing, and 2 when a list was missing and none was stored.
The contract is `docs/agents/contracts/amazon-lists-precollection.md`.

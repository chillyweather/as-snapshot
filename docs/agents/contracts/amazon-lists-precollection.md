# Amazon Best Sellers lists pre-collection (Issues #1319, #1320, #1321, #1322, #1323, #1324)

The Amazon list pass reads the amazon.com Best Sellers list of each nonfiction category configured in `configs/amazon-best-sellers.json` and stores a dated snapshot of it in the Amazon list history.
Each list is read once a week, on its weekday; a list is missing when the history has no snapshot since its due date (the newest date on or before today that falls on its weekday).
The weekly run makes no request to the Best Sellers lists and never starts this pass; its offline `amazon-lists` stage only reads the history (below).
When the operator or the editor asks to collect or refresh the Amazon lists, use:

```
./scripts/collect-amazon-lists
```

It reads the missing lists, oldest due date first, at most two a pass (`lists_per_pass`).
`--list <id>` (repeatable) reads only the named lists, still only when missing and still at most two.
A list is two pages, 90 seconds apart, so a pass of two lists takes about five minutes; a pass may take at most 15 minutes (`pass_allowance_seconds`) and send at most four requests, the retry included (`max_requests_per_pass`).
A manual pass runs whenever asked, also on a date a scheduled pass already ran, unless another pass is running.
It makes live requests, so in Codex the single tool-level sandbox-permission request is attached to the full `./scripts/collect-amazon-lists` invocation, with this Russian rationale:

«Для обновления списков Amazon нужен сетевой доступ. Разрешить запуск?»

It prints counts only, never a title or an author: lists requested, stored, failed by reason code, not due, left for the next pass, positions stored, cards stored, print positions, whether the pass used its retry (`retry_used`, 0 or 1), raw pages written and not written, whether the pass record is complete, and one line per failed list with its reason code.

| Exit | Meaning |
|---|---|
| 0 | At least one list was stored, or no list was missing (nothing to do). |
| 2 | A list was missing and none was stored, or the pass could not start (`amazon_pass_in_progress`, `amazon_config_invalid`, `amazon_unknown_list`, `amazon_history_location_refused`, `amazon_history_unusable`, `amazon_history_schema`). |

`./scripts/collect-amazon-lists --scheduled` is the server timer's form (`autoscout-amazon-lists.timer`, 00:40 Asia/Jerusalem, Tuesday to Saturday, #1325); it cannot be combined with `--list`.
It reads only the missing lists whose weekday is today's local date, and sends nothing: the journal keeps its output.

| Exit | Meaning |
|---|---|
| 0 | A list was stored or none was missing, or the pass was skipped with one Russian line and no request: on a weekday without lists (Sunday and Monday), on a date a pass already started (finished, failed or still running), while another pass holds the lock, or on code that has not passed `./scripts/check` on this machine (the run server's code gate). |
| 2 | A list was missing and none was stored, or the pass could not start; the last line names the stage `amazon-lists-precollection` and the reason code. |
| 1 | An unexpected error; the last line names the stage and `unexpected_error`. |

A list fails, and nothing of it is stored, on any of these reason codes:

- `amazon_refused`: a bot-check page (a form to `/errors_page/validateCaptcha`, or the comment "To discuss automated access to Amazon data"; the words "automated access" in a book's title are no refusal), or any non-blank body under 20 KB that embeds no position list, whatever its status and even when cut short. A compressed body that ends before its stream does is checked on the text it decoded to so far, and so are the bytes received before the connection broke the body off, before another error ended the read, before the request's deadline passed, or before the request was given up; that text is never read as a list.
- `amazon_wrong_heading`, `amazon_card_count`, `amazon_card_mismatch`, `amazon_card_incomplete`, `amazon_malformed`: the page is not the configured category's list in the shape the checks read. A complete HTTP 200 answer with a blank body is `amazon_malformed`, and the pass goes on.
- `amazon_rank_gap`: the embedded ranks are not the page's contiguous range, or page 1 embeds fewer than 50 ranks while it still links to page 2 (on the `/zgbs/` or the `/gp/bestsellers/` route).
- `amazon_truncated`: the transport cut the body (including a body shorter than its declared `Content-Length`, and a compressed body that ends before its stream does), or the body ends before the card grid's closing `</ol>`.
- `amazon_http`: a status other than 200, a redirect, no answer, an answer the connection broke off, or an address that is not page 1 or 2 of a configured list (never requested).
- `amazon_list_shifted`: one identifier holds two positions of the list, as when the list reshuffled between its two pages.
- `amazon_marketplace_unsupported`: no request is made.
- `amazon_snapshot_exists`, `amazon_history_unusable`: the history refused the snapshot or could not be written.
- `amazon_time_budget`: the next pause or request would have taken the pass past its 15 minutes before all of the list's pages were read, including a list whose transient failure had no time left for its retry (that retry is not sent and not counted).
- `amazon_request_cap`: the next request would have been the pass's fifth (`max_requests_per_pass`) before all of the list's pages were read. No further request is made; a list whose pages were all read is still stored, and every selected list not yet read (a list read in part included) fails with this code, and the next pass reads them.
- `amazon_web_door_refused`: the Web Door refused a request before sending it (its `amazon` Host Policy entry's cap used up, a refused host or path, an unreadable address, a machine that is not the run server (`run_server_only`), or the door's files that count the cap cannot be written (`web_door_state_unavailable`)). It is never retried and ends the pass: no further request is made, every list not yet read fails with this code, and the pass's report names the door's reason code (`web_door_reason_code`) and its entry (`host_policy_entry`).
- `amazon_request_abandoned`: a request still running a few seconds after its deadline was given up. Its connection may still be talking to Amazon, so it is never retried and it ends the pass: no further request is made and every list not yet read fails with this code. The bytes it received before it was given up are kept as its raw page and checked for a refusal; when they are one, the pass ends as `amazon_refused` instead.

The other lists of the pass are unaffected, and a list stored earlier in the pass is still reported.

**Retry.** A page that got a 5xx, no answer (a connection error, or a timeout of its own) or a cut-off body is requested once more after the normal pause, at most once in the whole pass.
`retry_used` is 1 only when that request was sent; a retry the time allowance leaves no room for is not counted.
The retry is one of the pass's four requests and is sent only when a request is still left under the cap: two lists of two pages fill the four, so a retry happens only when a list ended on page 1. A transient failure whose retry no longer fits is not retried and fails its list with its own reason code (`amazon_http`, `amazon_truncated`).
A second failure fails that list alone with its reason code; a later transient failure in the same pass fails its list without a retry.
A refusal is never retried, and neither is an abandoned request, any other status, a redirect or a page that fails a check.

**Time allowance.** The allowance bounds the requests, not the storing.
Before each pause and each request the pass checks the time it has left; when the next pause or request would take it past 15 minutes, it stops.
A list whose pages were all read is still stored, even when storing it ends past the 15 minutes; every selected list not yet read (a list read in part included) fails as `amazon_time_budget`, and the next pass reads them.
Each request's timeout is the shorter of 30 seconds and the time left, never under a second, and a request that is still running a few seconds after that deadline is given up (`amazon_request_abandoned`), which ends the pass.

**One pass at a time.** The pass holds the operating system's lock (`flock`) on `pass.lock` beside the history file's real location (a `history.sqlite3` that is a symbolic link takes the lock beside the file it points to) for its whole duration; the lock goes with the process, so a pass that dies leaves no stale lock, and the file is never removed.
The pass checks the history's location and takes the lock before it opens the history file, so a pass started while another one writes the history finds the lock held at once and never waits on the file.
A `pass.lock` that is itself a symbolic link is never opened through: the pass makes no request and fails with `amazon_history_unusable`.
A manual pass that finds it held makes no request, prints a failure with `amazon_pass_in_progress` and exits 2; a scheduled one prints its Russian line and exits 0.
Do not remove the lock file or wait in a loop for it.

**The pass record.** A pass that selects a list is recorded in the history before its first request: its date and start, whether the timer started it, then for each selected list `stored` or `failed` with its reason code, and its end.
A pass whose record cannot be started makes no request (`amazon_history_unusable`).
The record answers whether a pass started on a date, the last pass (date, scheduled or not, ended or not), and for each list its last outcome with its reason code and the date of its last good snapshot.
A pass with nothing missing is not recorded.

**Raw pages.** Every body the pass received, refusals, failed pages and the bytes of a request given up included (an empty body is not), is written to `raw/<YYYY-MM-DD>/<marketplace>/<list_id>-p<n>-pass<id>.html` beside the history file's real location, as the lock is, so a pass through a linked `history.sqlite3` and one through the real path keep and prune the same pages (`-pass<id>-retry.html` for the retry), where `<id>` is the pass's identifier in the pass record, so a later pass on the same date never replaces an earlier one's pages; outside the checkout and never committed.
A body that decodes to no text (a compressed body whose checksum fails) is kept as the bytes that arrived, at most 3 MB.
A date or marketplace folder that leads into the checkout or the review page is not written, and a raw page never replaces an existing file or writes through a link at its name.
Each pass removes the date folders more than seven days older than its date; an old date folder that is a symbolic link is removed itself, never what it points to.
A raw page that cannot be written never fails the pass; the count says so.

Boundaries:

- The pass requests only the two list pages of a configured category, never a product page, the internal request that loads the remaining cards, or any other address.
- It presents a browser User-Agent on the operator's decision (ADR 0026), with no cookies, login, delivery location, proxy (one set in the environment is ignored) or browser automation, one request at a time, and at most one retry a pass.
- Every request goes through the Web Door under the one `amazon` Host Policy entry (`configs/host-policy.json`), which covers every Amazon site: a pass's first request waits until the entry's 90 seconds have passed since any other Amazon request of any process on the machine, a running night's included (#1391), a wait the pass's 15 minutes pay for or the pass stops as `amazon_time_budget` with nothing sent. A configuration whose `pause_seconds` is below the entry's delay, whose `max_requests_per_pass` is above its cap, or whose sites fall outside that one allowed entry is refused (`amazon_config_invalid`).
- The `amazon` entry is read only on the run server (`run_server_only`). On another machine the door refuses the pass's first request by name before any connection; the pass ends as `amazon_web_door_refused` with `web_door_reason_code` `run_server_only`. Do not override it to read Amazon from a development machine: `AUTOSCOUT_MACHINE_ROLE=run-server` in front of one command is for the run server itself, when its role is not yet recorded (`docs/operator/web-door.md`).
- It sends at most four requests a pass, the retry included, whether scheduled or manual, with or without `--list` (Amazon refused the fifth request in a row from the home address on 2026-12-04). Do not raise `max_requests_per_pass` or run passes back to back to read more lists.
- It never goes past a bot check. A refusal ends the pass at once: no further request is made, every list not yet read fails as `amazon_refused`, and the refusal is reported. Do not run the pass again to work around it, and do not change the pause, the headers or the address to get through.
- Any request an agent makes to an Amazon site outside the pass (a probe, a fixture recording, a check) is spaced 60 to 90 seconds apart, counted across all national Amazon sites and all threads, never while a pass runs, and stops at a refusal (ADR 0026).

The history is one SQLite file on the machine, outside the checkout: `history.sqlite3` in `AUTOSCOUT_AMAZON_LISTS_DIR`, by default `~/.local/share/autoscout/amazon-lists/`.
A directory inside the checkout, or the review page's served directory, is refused (`amazon_history_location_refused`), and so is a path that reaches either through a symbolic link or runs through a link inside either.
A history directory or file that cannot be resolved (a symbolic link loop), created, opened or read as SQLite stops the pass before any request (`amazon_history_unusable`).
It is not part of the State Store, is never committed and cannot be rebuilt.
Snapshots are append-only: a stored snapshot is never rewritten, and nothing deletes or prunes one.

**One book (#1321).** `AmazonListHistory.book(isbn)` answers what the stored lists say about one print book, given an ISBN-13 or ISBN-10; it makes no request, takes no write lock, and stores nothing.
It returns one answer a marketplace on whose lists the book was stored, ordered by marketplace name; an invalid ISBN or one on no list returns none, and a Kindle or audio identifier is never matched.
Each answer holds the book's position in each list whose newest snapshot holds it (rank, previous rank in the list's snapshot before the newest, first-seen date, weeks on list), the rating and number of ratings of the newest card of that marketplace with its date (of several cards on that date, the one of the snapshot captured last, then of the first list by `list_id`, then at the best rank), and the date it was last seen on any list of that marketplace.
No value comes from another marketplace, and a week without a snapshot is skipped, never filled.

**The weekly stage (#1322).** The weekly run's `amazon-lists` stage runs after every completion stage (ISBN completion included) and before the review.
It opens the history read-only (`AmazonListHistory.read_only`: nothing is created, migrated or written, and a locked file is never waited on), makes no request, and never starts or waits for a pass.
All its reads of the history are one read transaction (`AmazonListHistory.reading`), so the lists, the marks and the counts describe one state of it even while a pass writes.
It checks every undecided Scouting Candidate whose own `isbn` is a valid ISBN-13 or ISBN-10 (never an original edition's ISBN), by ISBN only, and keeps the learned field `amazon_lists`, the Amazon List Mark, through the learned-field envelope (history, the snapshot rows and the feedback seal, as for the other learned fields).
The mark is a list of entries, one a marketplace, ordered by marketplace name: `marketplace`, `identifier` (the one at the book's best rank of that marketplace, the first list by `list_id` on a tie), `rating`, `ratings_count`, `rating_date`, `last_seen`, and `positions` as `book` answers them (`list_id`, `category_number`, `display_name`, `identifier`, `snapshot_date`, `rank`, `previous_snapshot_date`, `previous_rank`, `first_seen`, `weeks_on_list`).
When a marketplace's answer has positions, that marketplace's entry is updated from it list by list; otherwise the stored entry stays unchanged, dates included, and no other marketplace's entry changes.
The update never moves the mark backwards, so a history rebuilt with fewer lists or restored from an older copy drops no position and rolls no date or rank back:
a stored position of a list is replaced by that list's new position when the new one is not older; it is removed only when the list has a stored snapshot newer than the stored position's date without the book (the book dropped off); otherwise (the list has no snapshot that new, or the history holds no such list) it is kept.
The rating, its count and date are replaced only by an answer that carries a rating (a rating or a count) dated no earlier than the stored one, so a newer card without a rating keeps the stored three; `last_seen` never moves backwards, and the entry's `identifier` follows the merged positions' best rank.
A list without a snapshot since its due date answers from its older newest snapshot, so its position does not change. A candidate without an ISBN, or on no stored list, gets no mark, and no mark is ever erased.
The run artifact `amazon-lists.json` holds counts and codes only: `lists.current` (marketplace, list, snapshot date) and `lists.missing` (marketplace, list, due date, last good snapshot, reason code: the last pass's failure since the due date, else `amazon_list_not_read`), or `lists.reason_code` when the configuration cannot be read; `candidates_checked`, `candidates_with_isbn`, `candidates_found`, `marks_set`, `marks_changed`; and `marketplaces.<name>` with `candidates_found` and `stored_positions` (`print` and `other`, over each list's newest snapshot).
No outcome stops the run. Only when nothing exists at the history's path does the stage log `skipped` with `amazon_history_missing`, creating nothing; a history it may not or cannot read logs `skipped` with `amazon_history_location_refused`, `amazon_history_schema` or `amazon_history_unusable` (a directory or another non-regular file at the path, a directory that refuses access, a file another process holds locked).
A skipped stage changes no mark in Candidate History, and the marks it holds are still projected onto the snapshot rows.
The weekly run's report lock is taken only around the write; when another writer (a render, a feedback step) holds it, the stage logs `skipped` with `weekly_report_transaction_in_progress` and writes no state.
The mark states what the page showed; order, tabs, visibility, priority and scores never read it (ADR 0026).

**On the review (#1323).** Each marketplace entry is one plain line of the card's «Бестселлеры Amazon» detail, in the mark's order, starting with the site's name taken from the entry («Amazon.com: 4,6 · 12 345 оценок · № 32 в Biographies & Memoirs, 8 июля»).
Category names stay as the site shows them; the rating has a decimal comma and the count a no-break space between thousands with its Russian plural; every position carries its snapshot's date, and the rating's date is added («(на 1 июля)») only when it is none of the dates the line shows.
An entry on no list of its site any more reads «в списках бестселлеров до <last_seen>»; a missing rating or count, or a malformed value, is left out.
The lines are on the HTML card, in the Markdown review's «Бестселлеры Amazon» column, in the editor CSV's `Amazon lists` column (one cell, newline-joined) and in the review cards' `amazon_lists`; the columns appear only when a book in the review has a mark, and an unmarked book's card is unchanged. No chip, stripe or new colour (rejected by the editor on 2026-11-15).

The server timer (00:40 Asia/Jerusalem, Tuesday to Saturday) is `deploy/server/autoscout-amazon-lists.timer` (#1325); a pass systemd stops gets the «AutoScout: сбор Amazon <date> — остановлен» report, one that exits with its own code (0, 1 or 2) none; any other exit status gets the report too, such as a launcher the wrapper cannot run (126 or 127) or an old wrapper's 64.

**Reporting (#1324).** Nothing here starts or waits for a pass, and the history is opened only read-only (`autoscout/amazon_list_reporting.py`).

- *Weekly completion.* When `amazon-lists.json` has a configured list in `lists.missing` (a pass still running counts the lists it has not stored), names no lists because the configuration cannot be read, or the stage was skipped because the history cannot be read (`amazon_history_missing` included: a machine without the history has every list missing), the completion names «Amazon Best Sellers» among source problems («не удалось проверить: Amazon Best Sellers»): the name only, no list, code or path. It is a failed source («не удалось проверить») when the run's date had a collection that failed: a list due that date is missing, or the history or the configuration cannot be read; otherwise the lists are only still missing and it is a skipped one («пропущено»). For the failure streaks the run's date counts on its own, and only a date with lists due is an attempt (the stage's `due_today`, the lists configured for the run's weekday): failed when a list due that date is missing or the history cannot be read, collected when every list due that date is current, even while a list of an earlier date is still missing and named («пропущено»), so a failed Tuesday and Thursday around a good Wednesday are never two failures in a row; on a date with no list due the lists are named without an attempt (`amazon_no_pass_due`, a deliberate skip), so a failed Saturday stays one failed attempt through Sunday and Monday. A configuration that cannot be read is a failed attempt every date, also when the history cannot be read either (`amazon-lists.json` then keeps both reason codes, `reason_code` and `config_reason_code`). It asks for attention only at the streak threshold. No problem when every list has a snapshot since its due date, also on Sunday and Monday, whose due dates fall on the week's Tuesday to Saturday. A stage skipped for a busy report lock, or failed, names nothing.
- *Morning report.* One line on the newest pass recorded on the run's date, only when lists are configured for that weekday (none on Sunday and Monday): «Сбор списков Amazon: собран, списков сохранено: 2.», «… собран частично, списков сохранено: 1; не сохранены: Science & Math (amazon_list_not_read). Дочитать вручную: ./scripts/collect-amazon-lists --list science-math.», «… не удался, не сохранены: …»; the manual pass names with `--list` each list of the night not saved (every list of the night when no pass ran), since without `--list` it would read the oldest missing lists, which may be others; a list of another weekday that a pass of that date failed is named among the lists not saved but not in the command, which stays bare when no list of the night is left. When any pass recorded on that date failed a list as `amazon_refused`, not only the newest, the partly failed and failed lines end «Amazon отказал; сегодня вручную не повторять.» instead of naming the manual pass, which must not be rerun to get around a refusal, «… начат и не завершён (ещё идёт или был прерван).», «… сегодня не проводился, хотя на эту ночь назначены списки. …», or that the history file is missing or cannot be read. A list of the night that the ended pass recorded no outcome for and that has no snapshot dated that night (a later snapshot does not count) is not saved (`amazon_list_not_read`).
- *Doctor.* Where `amazon-best-sellers.json` lies beside the weekly config (the checkout's `configs/`), `./scripts/doctor` adds `facts.amazon_lists` (`status`, `history_file`, `last_pass` with `date`, `finished`, `scheduled`, and per list `last_good_snapshot`, `last_failure_date`, `last_failure_reason_code`) and the lines «Списки Amazon: последний сбор <date>, завершён.» and «— <list>: последний снимок <date>; последний сбой <date> (<code>).». A missing history file is named by its file name («Списки Amazon: файла истории history.sqlite3 на этой машине нет.»), without a claim of why it is missing (never written, deleted or moved), never as a finding: the verdict and exit code do not change.
The procedure is in `docs/operator/amazon-lists.md`.

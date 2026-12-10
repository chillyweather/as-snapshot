---
status: accepted
---

# The Amazon list pass presents a browser, and its history stays on the machine

Issues: #1319, #1320 and #1322, part of #1317.

## Context

The editor judges a foreign book by how US readers received it: its amazon.com star rating, number of ratings and place in the Best Sellers lists.
A probe on 2026-12-03 and a check on 2026-12-04 showed that a plain request is served a Best Sellers category page in full, with the identifier and rank of all 50 positions and cards for the first 30, but only when it presents a browser User-Agent.
Product pages are refused to plain requests and to a headless browser alike.
On 2026-12-04 three list-page requests went out from one address on the development machine: page 1 at 08:47 UTC and page 2 at 10:57:02 UTC were served, and the next request, at 10:57:23 UTC (21 seconds later), was answered with HTTP 200 and a bot-check page (a form to `/errors_page/validateCaptcha`).
On 2026-12-03 the same address had made 13 product-page requests, which were refused.
What is known of the refusal of 2026-12-04 (corrected with #1320): about twelve requests in about two minutes from the development machine, spread over amazon.com and five other national Amazon sites and sent by two agent threads that did not know of each other, ended in it.
The address was served again about six and a half hours later.
Amazon appears to count requests across its national sites.

Every other AutoScout request names AutoScout in its User-Agent (`collector_request_headers`).

## Decision

**The pass presents a browser User-Agent, on the operator's decision.**
The Amazon list pass sends a current desktop browser User-Agent and an `Accept-Language` header, because Amazon serves the list pages only to a browser.
The operator accepted this for the Best Sellers list pages alone, at four requests a night and twenty a week, one at a time with 90 seconds between them; legal questions are handled outside the code.
It sends no cookies, login or delivery location, uses no proxy (not even one set in the environment), follows no redirect, uses no browser automation, and never requests a product page or the internal request that loads the remaining cards.
Each request is opened through the Web Door (ADR 0028) under the one `amazon` Host Policy entry, with a `ProxyHandler` that has no proxies and no redirect followed (#1390).
This exception is not a pattern: no other source presents a browser identity by habit, and a new one needs its own decision.

**It never goes past a bot check.**
A refusal shape (the bot-check page, its comment about automated access to Amazon data, a very small non-blank page without the embedded list, or a page the shared blocked-response detection recognises), whatever its status and even when cut short, including the text a compressed body decoded to before it ended, ends the pass at once.
No further request is made, every list not yet read fails as `amazon_refused`, and the refusal is reported.
The pass does not retry around a refusal, slow down to continue, rotate addresses, use a proxy or a disguised browser, or handle a CAPTCHA.
Only a transient failure (a 5xx, no answer, a cut-off body) is requested once more, after the normal pause and at most once a pass (#1320).
One pass runs at a time, under an operating-system lock, and a pass spends at most 15 minutes.
A pass sends at most four requests, the retry included (`max_requests_per_pass`, the operator's decision of 2026-12-05): on 2026-12-04 Amazon refused the fifth request in a row from the home address.
The retry is sent only when a request is still left under that cap.

**Requests outside the pass are spaced as the pass's are (operator's rule, 2026-12-04).**
Any ad-hoc request an agent sends to an Amazon site (a probe, a fixture recording, a check) is spaced 60 to 90 seconds apart, counted across all national Amazon sites and all threads together, and stops at a refusal: no retry and no change of headers or address.

**The history is a machine-local file outside the State Store.**
The Amazon list history is one SQLite file on the run server, outside the checkout (`AUTOSCOUT_AMAZON_LISTS_DIR`, by default `~/.local/share/autoscout/amazon-lists/history.sqlite3`); a directory inside the checkout or the review page's served directory is refused.
It is not part of the State Store, is never exported to Git, and only its own module opens it.
Snapshots are append-only, a list has at most one snapshot a date, and every snapshot and position names its marketplace.
The file cannot be rebuilt: the pages it was read from are gone, so losing it loses the history and nothing else, and the next pass starts a new one.

**The Amazon List Mark does not rank (#1322).**
The weekly stage `amazon-lists` writes the mark from the history by ISBN, offline, and states what the page showed: rating, number of ratings, positions and their dates.
Order, priority, tabs, visibility, the editorial-fit score and its shadow report never read it, and a book without a mark is treated exactly as before.
The signal is unproven: coverage is unknown and may be low, so a mark that moved or hid books would favour the few US print editions in a top 100 over everything else.
The run artifact's counts exist to measure it; using the mark for anything but display needs its own decision.

## Consequences

The weekly State Store and its Git export do not grow by the lists, and a clean checkout cannot delete them.
Nothing protects the file but the machine's own backups; its loss is to be reported by the doctor (#1320 and later).
A change in Amazon's page shape fails the affected lists closed with a reason code rather than storing a wrong list; the parser is then updated from the recorded page.
The review shows the mark as one quiet line of text (#1323); a test keeps the review's order, tabs and visibility identical with and without marks.

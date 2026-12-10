# Issue #1319 Amazon Best Sellers fixtures

Recorded on 2026-12-04 from the development machine by plain HTTP GET with a desktop Chrome User-Agent, `Accept-Language: en-US,en;q=0.9` and no cookies, one request at a time (the first step of #1319; the requests are listed in the comments on #1317 of that day).

- `biographies-page-1.html`: Best Sellers in Biographies (amazon.com category 2), page 1, `https://www.amazon.com/Best-Sellers-Books-Biographies/zgbs/books/2/`, 08:47 UTC, HTTP 200, 672,806 bytes. The embedded list holds ranks 1 to 50; the page sends cards for ranks 1 to 30.
- `biographies-page-2.html`: the same category, page 2, `https://www.amazon.com/gp/bestsellers/books/2?pg=2`, 10:57:02 UTC, HTTP 200, 680,866 bytes. The embedded list holds ranks 51 to 100; the page sends cards for ranks 51 to 80, and card 80 shows no rating.
- `refusal-bot-check.html`: the answer to the next request, `https://www.amazon.com/gp/bestsellers/books/2`, 10:57:23 UTC, HTTP 200, 3,781 bytes: the bot-check page with a form to `/errors_page/validateCaptcha` and a comment about automated access. Kept whole, byte for byte.

The two list pages are trimmed to about 119 KB each.
Kept byte for byte: the `<title>`, both `<h1>` headings («Amazon Best Sellers» and «Best Sellers in Biographies»), the whole grid from the element carrying `data-client-recs-list` through the closing `</ol>` with every card unchanged, and the pagination `<nav>`.
Dropped: everything else, namely the head's scripts, styles and meta tags, the navigation, the category menu, the other carousels and the footer; a minimal document wraps what is kept.
The bad pages the tests use (wrong heading, rank gap, changed identifier, missing rating, cut pages) are derived from these copies in the test module.

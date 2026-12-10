# Issue #1279 Shinsho Taisho page fixture

`issue-1279-shinsho-taisho-page.html` is a trimmed copy of the Shinsho Taisho 2026 page, https://www.chuko.co.jp/all-label/chuokoron/shinsho_award/, saved on 2026-11-29 for the award-list probe of that day.

The markup of the award area is kept as the page serves it: the `p.lead` paragraphs, the image-only headings, the `section.taisyo`, `section.rnk2` and `section.rnk3` rows with their review and profile blocks, the `ul.rank-list` rows 4-20 with their tied rank images, and the single `div.award-area`.
The trimming removed the `<head>` apart from its charset and title, the site navigation, the scripts, the embedded videos and most of the footer, and cut each review, interview and profile paragraph to its first 24 characters followed by `…`.
No row, heading, lead paragraph, review heading or class attribute was changed.

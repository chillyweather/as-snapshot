# Issue #1251 Nonfiction.fr review-page fixture

Derived on 2026-11-27 from a plain HTTP GET of the Nonfiction.fr review page `https://www.nonfiction.fr/article-12935-bruler-des-livres-puis-des-hommes.htm` (headline *Brûler des livres, puis des hommes*, a review of *Autodafés. Ces livres qu’on brûle* by Leo Löwenthal), the row's own evidence page that the 2026-11-27 run rejected as `title_mismatch`.

The live page is 75 KB.
`bruler-des-livres.html` keeps, byte for byte, the `<title>`, the empty `og:` meta tags, the headline section with its `<h1>` and reviewer byline, the `<aside class="post-content__book">` book card, the tag aside, and the start of the review `<article>`.
The review body is cut to its lead paragraph and the first two paragraphs, each shortened to an excerpt ending in `[…]`.
Navigation, the logo, scripts, the donation block, related articles and the footer are dropped.

The book card names one book: `Autodafés. Ces livres qu’on brûle`, author link `fiche-auteur-5868-leo-lowenthal.htm` → `Leo Löwenthal`, `2026`, `Rue d'Ulm`, `144 pages`.

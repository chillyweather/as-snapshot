# Issue #1250 Eyrolles product-page fixture

Derived on 2026-11-27 from a plain HTTP GET of the Eyrolles product page `https://www.eyrolles.com/Loisirs/Livre/autodafes-9782728809141/` (*Autodafés. Ces livres qu’on brûle*, Leo Löwenthal), the page the 2026-11-27 run rejected as `title_mismatch`.

The live page is 778 KB.
`autodafes.html` keeps, byte for byte, only what the grounded-description parser reads: the charset, `<title>`, the meta description, the `og:` meta tags, the one JSON-LD block, and the `<h1 itemprop="name">`.
Everything else (navigation, scripts, styles, related books) is dropped.

The JSON-LD `DataFeed` holds one `Book` named `Autodafés` with the author and description, and prints the ISBN `9782728809141` only on its single `workExample` edition.

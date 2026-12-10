# Issue #1300 author-spelling fixtures

Answers recorded on 2026-12-03 for David Macaulay, from the pass's own `LiveSourceFetcher` (client name `AutoScout Russian-edition check`), two requests two seconds apart.
Each file is trimmed to what the parser reads, and is metadata only: no description, annotation, review or sample.

- `macaulay.rsl-author-makolei.json`: the State Library's `ajax-search` answer to `author:(Маколей Дэвид)`, the spelling of Wikidata's Russian label: no record (`TotalHits` 0).
- `macaulay.rsl-author-makoli.json`: its answer to `author:(Маколи Дэвид)`, the spelling the catalogue credits: `TotalHits` 11 and the ten result cards of the first page, each keeping the title line, the author line, the bibliographic line and the record link, as in `issue-1181-russian-editions`.

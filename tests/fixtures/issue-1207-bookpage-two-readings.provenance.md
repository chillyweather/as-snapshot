# Issue #1207 BookPage two-readings fixtures

The BookPage Nonfiction capture and its Codex extraction from two weekly runs, copied unchanged from the run directory `runs/current-weekly-pilot-russian/` as committed by the weekly workflow.

- `2026-11-20/`: commit `56c710c9` (2026-11-20). The extraction reads *Don’t Hike Naked in Switzerland* as by Patrick Kinsella.
- `2026-11-21/`: commit `12884f9c` (2026-11-21). The extraction reads *Don't Hike Naked in Switzerland* as by the publisher brand Lonely Planet.

Both rows cite the same review page, `https://www.bookpage.com/reviews/dont-hike-naked-switzerland-patrick-kinsella-review/`, as their `source_url` and `evidence_url`; the configured list page of the source is `https://www.bookpage.com/genres/nonfiction/`.
The 2026-11-21 capture prints "Lonely Planet’s playfully illustrated Don’t Hike Naked…", which is why the #850 author check admitted the brand.

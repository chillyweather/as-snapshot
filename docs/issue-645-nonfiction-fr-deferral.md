# Issue #645: Nonfiction.fr helper-field deferral

Nonfiction.fr Critiques is the only affected source the extraction-contract
fix cannot reach.

## Why this source is different

`autoscout/source_collectors/nonfiction_fr.py` is a live RSS collector with
its own metadata parse.
It never calls `extraction_contract`, so declaring `fr` and giving `generic`
the helper contract change nothing for it.
It has no extraction model, so it cannot translate or transliterate on its
own.
A deterministic collector must never invent helper values.

## What is ready

The collector accepts the same version-1 helper sidecar as the Codex path
(`helper_metadata_file` plus `helper_metadata_sha256` on the source).
When configured, each French mention gains `english_title`,
`search_translation`, and `author_transliteration_note` from the curated
sidecar row, the authoritative French title and authors stay untouched, and
`helper_attached_count` in the collector debug metadata reports how many
mentions matched.
Proven by `test_helper_sidecar_attaches_english_helpers_to_french_mentions`.

## What is deferred

Nobody curated a sidecar for this source, so the collector itself still writes no English title.
Proven by `test_replay_without_sidecar_reports_zero_attached_helpers`,
which pins `helper_attached_count == 0` and no `english_title` key.

The 9 existing rows are covered by the Issue #645 English-title backfill
like every other affected row: they are existing history, not a forward
collection decision.

## Resolved by #1252

The English title of a book from this source, or from any other deterministic non-English collector, now comes from the original-edition completion pass (`autoscout/original_edition_completion.py`).
Its proposal model, which already reads every new book from a non-English list, also renders the edition's title in English when the book has none.
The rendering is stored fill-only as a `generated_rendering`, so the review marks it as a machine translation, and a sourced published title from a confirmed English original wins over it.
The collector stays deterministic and invents nothing; a curated sidecar row still wins over a later rendering, because the pass never replaces an existing English title.

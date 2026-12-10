# Identity correction

The confirmation boundary is in `AGENTS.md` under "Identity correction as a confirmation boundary"; this file is the procedure.
Read it in full before the first `probable-duplicates` dismissal or `merge-candidate-identity` call.

`python -m autoscout probable-duplicates --state-dir runs/current-weekly-pilot-russian`
lists probable pairs read-only (#855); a listed pair is a candidate for the
steps below, never a merge decision. Dismissing a pair the editor rejects is
two-phase: preview with `--dismiss <key> --dismiss <key> --reason "<editor
words>"`, then the same call with `--confirmed-by-editor` only after the
editor confirms.
A pair with the signal `same_evidence_url` (#1207) is one title whose
authors disagree but whose records cite the same per-book evidence URL of one
source: a page whose path names that title as one book's page and adds at
most one word after it, never a list, roundup, chart, topic, author, tag or
search page. The rule reads only the address: a page whose address names one
title and nothing more is taken as that book's page.
It is still only a candidate for the steps below.
A pair with the signal `same_catalogue_work` (#1353) is two records whose
found Work Ages name the same Open Library work, whatever their titles and
author spellings. It is a `possible_editions` pair: a translation is an
edition, not a duplicate to merge by default. It is still only a candidate
for the steps below. Only an address that names one Open Library work
identifier (`/works/OL<digits>W`) links, and a record without a title links
nothing. The different-title rules still need a shared surname. The signal
`catalogue_work_only` says no other rule reports the pair. A shared
catalogue work never withholds a card from the review by itself (#1374).

1. **Prepare** the correction payload (exact source identity keys and
   canonical identity key) outside canonical state files. No state, Git,
   network, or model side effects before confirmation.
2. **Run** `merge-candidate-identity --dry-run` — this computes the merge
   plan with zero mutation.
3. **Explain** in Russian with one question that includes:
   - **Every** exact source identity key (do not truncate).
   - The **canonical identity key**.
   - The **canonical title and author display** (the editor-facing book
     identity that will replace the merged records).
   - How many references will be rewritten.
   - What is preserved (feedback, visibility, history).
   - The **chosen canonical description** and its retained provenance and
     evidence whenever the records disagree about the description.
4. **Only after explicit confirmation**, re-run the same correction
   without `--dry-run`, then automatically rerender and finalize.

Two duplicate records can each carry an independently generated Russian description and its own `description_provenance`.
The merge never picks one on its own.
The correction artifact resolves the conflict explicitly with a `description_resolution` block.
The block names `canonical_source_identity_key`, the `observed_descriptions`, and the `observed_description_provenance` the editor was shown, repeated verbatim apart from surrounding whitespace.
A missing, extra, stale, or incompatible entry fails the correction before any state file is written.
Without the block the merge still refuses conflicting durable content.
Different editor decisions are resolved the same way with an `editor_decision_resolution` block; two `maybe_watch` decisions with different return dates (`editor_return_date`) are different decisions, while a dated and an undated record are not (#1203); the confirmation question names every decision verbatim and which one becomes canonical, and the others are kept in an audit field (#917).
The full artifact shape is in `docs/cli-reference.md`.

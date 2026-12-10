# Editor-feedback commands and previews

Read this file in full before the first `record-feedback`, `record-feedback-batch` or `editorial-profile add` preview.
The confirmation boundary and the rules that hold in every session (steps 4 to 6, verbatim notes, the weekly-run refusal and the important constraints) are in `AGENTS.md` under "Mandatory editor-feedback protocol"; the step numbers below are the same as there.

## Phase 1 — Preview (no mutation)

1. **Resolve the exact candidate.** Use the Candidate History
   (`candidate-history.json`, or one file per book under
   `candidate-history/`) or latest scouting candidates
   (`latest-scouting-candidates.json`) state files — never guess from a
   loose title or anecdotal memory. If the candidate cannot be found, stop
   and report the resolution failure.

   When the editor returns a review (Markdown, HTML copy, or CSV rows),
   resolve every returned row with the read-only resolver before any
   `record-feedback` preview (#851):
   ```
   python -m autoscout resolve-review-rows \
     --rows <returned rows .md|.csv|.json> \
     --state-dir runs/current-weekly-pilot-russian
   ```
   Every review row carries the durable Candidate ID (the `ID` column in
   Markdown, the ID line in HTML, `Durable Candidate ID` in CSV), and the
   resolver matches it first. Use only `resolved` rows for previews. Show
   an `ambiguous` row to the editor with every alternative (title, author,
   identity key, editor status) and ask which one is meant; never pick one.
   Report a `not_found` row as a resolution failure. A row resolved by
   title alone, or with `other_identities_share_title`, is named as such
   in the confirmation question.

   A number the editor names («Я 113 запрошу») is the book's permanent
   number, the `#` of the review (#1246). Resolve it through the lookup,
   never by counting rows of the review:
   ```
   ./scripts/review-cards --number <n>
   ```
   or a returned row with `#` through `resolve-review-rows`. A number a merge
   set aside names the surviving book. A row with only an unknown number
   is `not_found`, a resolution failure; a row that also carries a title
   resolves by the title with `review_number_not_found`, and the
   confirmation question names it as resolved by title alone. A review returned before the `number-books` migration carries
   row positions in `#`: a number never overrides a title, an author or an
   ID, and a row whose number names another book than its title or author
   (`review_number_and_title_disagree`, `review_number_and_author_disagree`)
   is shown to the editor like any other `ambiguous` row.

2. **Run the preview command without `--confirmed-by-editor`.**
   - For per-candidate feedback:
     ```
     python -m autoscout record-feedback \
       --identity-key "<full Candidate ID>" \
       --status <interested|maybe_watch|reject|already_known|needs_deeper_analysis> \
       --note "<verbatim editor note>" \
       [--return-date YYYY-MM-DD] \
       --state-dir runs/current-weekly-pilot-russian
     ```
     The preview prints: matched title, author display, full Candidate ID /
     identity key, intended canonical status, the editor note verbatim, the
     resolved `return_date=` when given, the book's saved date as
     `current_return_date=` with `return_date_removed=true` or
     `return_date_changed=true` when the decision removes or changes it, and
     `confirmation_required=true`. Return code 3 means "preview shown,
     confirmation required." No state file is created or modified.

   - For a returned review file, preview all decisions in one batch
     (#1153); single-book `record-feedback` stays for conversation:
     ```
     python -m autoscout record-feedback-batch \
       --decisions <decisions.json> \
       --state-dir runs/current-weekly-pilot-russian
     ```
     The file is a JSON list, one object per `resolved` row (shape and exit
     codes in `docs/cli-reference.md`); a `maybe_watch` row may carry
     `return_date`. The preview prints every row, the count per status and
     `batch_digest=`; one bad row refuses the whole batch and stages nothing.

   - For Editorial Taste Profile entries:
     ```
     python -m autoscout editorial-profile add \
       --kind <hard-rule|soft-preference> \
       --scope <author|topic|publisher|source|source_family> \
       --subject "<subject>" \
       --quote "<verbatim editor words>" \
       --provenance "<conversation context>" \
       --state-dir runs/current-weekly-pilot-russian
     ```
     The preview prints: kind, scope, subject, the verbatim editor quote,
     the concrete future effect (a Hard Rule will hide matching candidates
     while remaining reversible; a Soft Preference will nudge ranking), and
     `confirmation_required=true`. Return code 3 means "preview shown,
     confirmation required." No profile entry is allocated or written.

3. **Present one concise Russian confirmation question** to the editor
   that includes:
   - The exact candidate identity that will be affected (title, author,
     full identity key).
   - The intended action (status, rejection, hide, hard rule, preference).
   - If both a per-book decision AND a standing profile rule are inferred
     from the same editor statement, explain and confirm them as two
     separate effects in that one question.
   - For a batch, one question covers the whole file: the row count, the
     count per status, and each row the preview flags with `warnings=`.
   - For a decision with a return date, both parts, for example
     «Наблюдать, вернуться 24.11.2027», so she can correct the day before
     anything is saved.
   - When the preview prints `return_date_removed=true` or
     `return_date_changed=true`, the removal or the change of the saved date,
     for example «дата возврата 31.01.2027 будет снята» or «дата возврата
     изменится с 31.01.2027 на 01.03.2027».

### Reading a return date from the editor's words (#1203)

The command accepts a date only together with `maybe_watch` and never reads
words; you resolve her phrasing to one ISO day before the preview.

- Any phrase that defers the action to a future time gives `maybe_watch`
  plus that date, whatever the verb. It is not a fixed phrase list; at least
  these work: «вернуться к данной книге через год», «посмотреть через год»,
  «запросить через год», «спросить в конце января», «пока рано, ближе к
  Лондону» (the London Book Fair). «Запросить через год» means "not now", so
  it is not `interested`.
- Her words are the note, verbatim, so the «Наблюдать» tab shows what she
  meant to do on return.
- A vague period resolves to its last day: «конец января 2027» is
  2027-01-31, «в 2028 году» is 2028-12-31. An event resolves to the last day
  of the period she ties it to («ближе к Лондону», when the fair's catalogues
  appear in late January: the end of January).
- A relative date counts from the day she said it (the date of her file or
  message), not the day it is recorded: «через год» said on 2026-11-24 is
  2027-11-24.
- Changing or removing a date is an ordinary new decision through both
  phases; a `maybe_watch` without `--return-date` removes the old date.

| Case | Example | Result |
|---|---|---|
| A date that is not a return date | «выйдет в марте», «издали в 2019 году» | No date; the status is what she said. |
| Now and later together | «запросить сейчас, если не ответят — вернуться через месяц» | `interested`, no date; ask her once whether she wants it watched instead. |
| A hedged reject with a time | «не подходит, может быть через пару лет» | `maybe_watch` with the date. |

## Phase 2 — Apply (after confirmation only)

7. **Re-run the same command with `--confirmed-by-editor` added.** The
   confirmed invocation must apply exactly the payload that was previewed.
   A batch also takes `--digest`. `staged_rows` above 0 with
   `state_export=failed`: rows staged; don't blindly repeat. Run
   `./scripts/doctor`, follow its action, then preview and confirm again
   (`batch_already_staged`: the rows were kept).

8. **After mutation**, rerender/finalize safely (re-run `run-mvp` to
   consume pending feedback, then `render-review` to refresh the review).

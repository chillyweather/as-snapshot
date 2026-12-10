# Applying one description to one book (#749)

Read this file in full before the first `./scripts/apply-description` call for a request.
The two-phase protocol of `AGENTS.md` ("Mandatory editor-feedback protocol") applies to every call.

## When to use it

- The editor gives the text of a description, or corrects the one on the card: «Замени описание книги № 41 на …».
- The editor asks the agent to find a description of one book: «Найди описание этой книги».

A remark that a description is bad is feedback (`docs/agents/contracts/editor-feedback.md`), not a request for a new text; when it is unclear which is meant, ask exactly one concise Russian clarification.
For a description that should be searched and checked by the code, use `./.venv/bin/python -m autoscout adjudicate-descriptions --only <identity key>` instead: it fetches the cited pages and checks them.
Never edit Candidate History, `scouting-candidates.json`, the latest candidates or any other state file by hand, and never put a single book through `apply-description-backfill`.

## Which origin

`--origin editor` is only for the editor's own words.
The text is stored with the provenance `editor-corrected`, the card shows «Описание исправлено редактором», and no stage and no agent text ever replaces it; only the editor's own next text does.
`--source-url` is optional.

`--origin agent` is for a text the agent wrote from pages it read at the editor's request.
It is stored with the provenance `backfilled` and needs at least one `--source-url`, one for each page the text rests on.
The card shows «Описание по исследованию, источники не проверены автоматически».
It never replaces a text the editor wrote (`editor_text_protected`).
The text must be the agent's own Russian prose, written from the facts on the pages: never copied or closely translated from a publisher, shop or review page.

A text the agent drafted and the editor then rewrote is the editor's; a text the editor only approved is the agent's.

## The text

Put the text into a UTF-8 file and pass it with `--text-file`.
The editor's text is stored verbatim: never translate, summarise, reword or correct it.
The one change is that line breaks and repeated spaces become single spaces; `new.text` in the preview is exactly what is stored, and `new.text_normalised` says when it differs from the file.
A text that is empty, not Russian, over 2,000 characters, reads as copied prose, is only a title or rank template («Тема обозначена в названии», «На 3 месте в рейтинге») or says it has no content is refused with the reason, and so is the placeholder.
The code does not compare the text with the book's title: never pass a bare title as a description.
Tell the editor the reason in plain Russian; never adjust the editor's text to pass.
A short text is allowed: the preview warns (`below_depth_floor`) and the card shows «⚠ Краткое описание».
A short text of the agent can be replaced by the description stages of a later run; the editor's cannot.

## The command

`./scripts/apply-description (--identity-key <key or Candidate ID> | --number <n>) --origin editor|agent --text-file <file> [--source-url <url> ...] [--state-dir <dir>] [--output-dir <dir>] [--config <file>] [--confirmed-by-editor --digest <digest>]`

`--identity-key` takes an identity key, an alias of one or a Candidate ID; `--number` the book's permanent number, also one a merge set aside.
An unknown or ambiguous book is refused; never guess.
`--state-dir` and `--output-dir` default to `runs/current-weekly-pilot-russian`, `--config` to the live weekly configuration.
A relative `--text-file` is read from the repository root.
The command is offline: no network, no model, no collection.
It prints one JSON object on stdout, except on exit 6; what the render prints goes to stderr.

## The two phases

1. Run the command without `--confirmed-by-editor`.
   It prints the preview and exits 3, writing nothing.
2. Ask exactly one concise Russian confirmation question. It must:
   - name the book (title and author, and its number);
   - show the old text and the new text;
   - for an agent's text, list the sources and say that they were not checked automatically;
   - name every entry of `effects` with `changes: true`: that a Hard Rule now hides the book from the review (`hidden_by_hard_rule`) or takes it out of the current candidates (`removed_from_current_candidates`), and its reason; that the review shows a card of it no longer (`has_review_card`); a change of priority; a change of the Visible Risk; a change of the profile notes;
   - name every `warnings` entry that matters to the editor (a short text, the editor's own earlier text being replaced).
3. Only after the editor confirms, run the same command with `--confirmed-by-editor --digest <digest of the preview>` added.
   The digest covers the text, the origin, the sources, the book's record and rows, the profile entries that match it and the previewed effects, so anything the editor did not see is refused (`digest_mismatch`): preview again and ask again.
4. Persist the state, as after other confirmed editor changes.
   The command has already rendered the review.
5. Acknowledge in one or two Russian sentences: which book, whose text, and any effect that was applied.
   The normal editor output contract applies (no paths, no Git).
   A description is not a taste entry, so there is no `Что AutoScout узнал` summary.

When the preview says `already_applied: true`, the same text, origin and sources are already stored: there is nothing to confirm.

## What the apply changes

- Candidate History, the current candidates, the latest candidates and the run's copy of history, for this one book, together or not at all.
- Beside the text: the stage outcome, rejection reason and not-yet-published date of the replaced text are removed.
- For a book in the current candidates, by the weekly rules: a `partial` Visible Risk screen is run again, the Hard Rules and then the Soft Preferences are judged.
  `effects.refreshes` is `applied_with_the_description`.
- For a book that is not in the current candidates only the description changes; `effects.refreshes` is `waits_until_the_book_returns`.
  A Hard Rule still hides its card, because the review judges the rules on every render.
- `hidden_by_hard_rule` and `has_review_card` are the review's own decision, with all its filters: the book's exclusion records, the books the editor hid, retired sources and decisions on another edition.
  `has_review_card` says whether the review shows a card of the book. `hidden_by_hard_rule` names the Hard Rule when only a rule keeps the card out, so a book another filter leaves out is not reported as newly hidden, and one that keeps another card is not reported as hidden.
  A book the editor hid can still be taken out of the current candidates (`removed_from_current_candidates`).
- The run's reports and the review are recomputed. No other book is judged again, so a Hard Rule added after the run counts only the books an apply hides.
- Confirmed calls on one report run one after another, each to its rendered review; a second one waits.
- From its read to the refreshed reports the command holds the report transaction that feedback finalization, the completions and the weekly stages take, so neither overwrites the other; the one that comes second is refused and is repeated.
- Pending feedback is kept, and a feedback run after the apply does not collect the sources again.

`stale` lists what was made from the replaced text and is only reported: the English Description reads as absent, the fit score stays, and a concluded (`screened`) Visible Risk stays.

## Exit codes

- `0`: the description is stored and the review rendered (`applied`), or it was stored already (`already_applied`): the reports and the review are refreshed and no canonical state changes.
- `1`: refused, nothing written: `book_not_found`, `book_ambiguous`, `book_without_identity_key`, `editor_text_protected`, `digest_mismatch`, `state_changed`, `weekly_report_transaction_in_progress`, `publish_failed`.
  `weekly_report_transaction_in_progress`: another command is writing the report; repeat the same confirmed command once, and when it is refused again and no command runs, escalate (Level 3) and never remove the marker file.
  `publish_not_restored` also ends with 1, but then the files could not be put back and the report stays closed: never repeat it, escalate (Level 3).
- `2`: an input error, nothing written: `text_invalid`, `text_is_placeholder`, `text_file_unreadable`, `source_url_required`, `source_url_invalid`, `too_many_source_urls`, `digest_required`, `directory_not_found`, `config_unusable` (the weekly configuration is missing or cannot be used), or state or run files that are missing, cannot be read or that the review cannot be rendered from (`state_unreadable`, `run_file_unreadable`; escalate, Level 3).
  A preview is refused for them as well; during a weekly run it is not refused for an unfinished report.
- `3`: a preview; nothing changed.
- `5`: the description is stored (`description_saved: true`), but the reports (`derived_refresh_failed`) or the review (`render_failed`) were not refreshed.
  Repeat the same confirmed command once; when it ends with 5 again, escalate (Level 3).
  When the repeat instead ends with 1 and `weekly_report_transaction_in_progress`, the failed render left the report closed: escalate (Level 3), do not repeat again and never remove the marker file. The description is stored, as the first call said, although the repeat prints `description_saved: false`.
- `6`: nothing written. It prints the lines every editor command prints then, `reason_code=weekly_run_in_progress` and a Russian sentence, and no JSON, also when the run started while the command waited.
  Tell the editor in Russian «Изменение не сохранено, потому что идёт еженедельный поиск», do not retry in a loop or remove the lock, and repeat the same confirmed command after the run finishes; the run may have changed the book, and then the command asks for a new preview.
  Previews are never blocked.

Under the SQLite State Store the state is exported to JSON only when the description is stored (exit 0 or 5), also by a repeat; a refused call exports nothing.
`state_export=failed` on stderr with exit 1 after `"description_saved": true` means the description is stored and only the JSON export failed: repeat the same confirmed command.

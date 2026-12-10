# Reason Catalogue command (Issue #1351)

The Reason Catalogue command sorts the editor's notes into her own recurring reasons.
It reads a decision corpus export (#929) and writes no state.
It is a Developer tool: run it only when the Developer (Dima) asks for it.
It is not an editor workflow, and its results are not mentioned in normal editor output.
The step-by-step run, from the corpus export to a committed catalogue, is in the [operator guide](../../operator/reason-catalogue.md).

## The three actions

```
./scripts/reason-catalogue draft  [--corpus-dir <dir>] [--catalogue <path>]
./scripts/reason-catalogue sort   [--corpus-dir <dir>] [--catalogue <path>] [--recheck <n>] [--seed <int>]
./scripts/reason-catalogue report [--corpus-dir <dir>] [--json]
```

- `draft` sends the notes of the ranking benchmark's development period (decided before its held-out boundary, 2026-11-01) to the model in one call. Held-out and undated notes are never sent. It writes a new proposal beside the catalogue, `configs/reason-catalogue.draft.json` by default. The Developer edits the proposal (merges, renames, drops reasons) and saves it as `configs/reason-catalogue.json`, or first runs `sort --catalogue <draft path>` to see it against the notes.
- `sort` labels every note with text against the catalogue. Notes go in batches of 20, up to four calls run at once, and one run makes at most 100 calls, retry pass and recheck included. The schema sent with each call allows only the catalogue's ids as reason ids. Labels are cached by note, catalogue version, prompt version and model pin, so a rerun labels only new or changed notes and retries failures; a new catalogue alone does not change the prompt version. `--recheck <n>` labels a seeded sample of `n` labelled notes again and reports the agreement; it replaces no cached label and has no retry pass. A sample larger than one run's calls can hold (100 calls of 20 notes) is refused.
- `report` prints the report of the last `sort` from the labels beside the corpus. No model call, no pin needed, nothing written. `--json` prints the same content as JSON.

`--corpus-dir` names one export directory; the default is the newest export under `data/decision-corpus/`.
`--catalogue` names the catalogue; the default is `configs/reason-catalogue.json`.

## How a note is judged

The model gives each note a verdict and a list of reasons, each reason with the words of the note behind it. Code drops a reason whose words are not in the note, or whose id is not in the catalogue, and decides the note's outcome:

| Verdict | Reasons | Outcome |
|---|---|---|
| `unreadable` | none | unclear, cause `model_said_unclear` |
| `no_reason` | none | no reason |
| `reasons` | at least one kept | reasons, with the dropped ones recorded |
| `reasons` | every one dropped | failure, cause `unknown_reason`, `span_not_in_note` or `span_not_in_note+unknown_reason` |
| `reasons` with no reasons, or another verdict with reasons | | failure, cause `answer_inconsistent` |

An item of the wrong shape, or an item number answered twice, is a failure with cause `answer_unparseable`; a note the answer leaves out is a failure with cause `missing_from_answer`. A call that fails as a whole (key, gateway, timeout) leaves all its notes failures with the client's cause. Failures are never cached.

After the first pass, the notes that failed in a call the model answered are sent once more in the same run, in fresh batches. Notes of a call that failed as a whole are not sent again in the run. A note that fails again keeps the cause of its last attempt. The retry pass's calls count against the 100-call ceiling; notes it cannot send keep their first cause, and the run exits 4. The run prints `retried=<n>`, the number of notes sent a second time, and the run record holds it as `retried`.

## What it reads and writes

- Reads the corpus export (`decisions.jsonl`, `manifest.json`), the catalogue and the `reason_catalogue` entry of `configs/codex-model-pin.json`.
  It reads the latest decision of each book; the note of an earlier decision that the editor later revised is not read.
- `draft` writes only the new draft proposal. It never overwrites a draft or a catalogue. The draft and the command's temporary files beside it are Git-ignored. Inside the repository a draft is accepted only directly under `configs/`, where Git ignores it; a `--catalogue` elsewhere in the repository is refused before anything is read. A draft outside the repository is allowed.
- The catalogue `configs/reason-catalogue.json` is a tracked file like any other: an uncommitted one in the run server's checkout blocks the weekly run. Save and commit it in a development checkout, through the normal pull request.
- `sort` writes `note-labels.jsonl`, `run.json`, `report.md` and `report.json` under `<corpus dir>/reason-catalogue/`, and its cache under `<corpus dir>/../reason-catalogue-cache/`. Both are in the Git-ignored `data/decision-corpus/`, because they hold her note text.
- It never writes the State Store, a run directory, the Editorial Taste Profile or feedback dimensions. Inside the repository a corpus directory is accepted only directly under `data/decision-corpus/`, so the labels and the cache stay Git-ignored; any other place in the repository, `runs/` and `configs/` included, is refused before anything is read. A corpus directory outside the repository is allowed.
- It takes no run lock and needs no run server, so it runs at any time, during a weekly run too.

## Model use and privacy

`draft` and `sort` are live, billed model calls on the `reason_catalogue` pin; `--recheck` adds calls.
The run prints the calls it made against the ceiling and the usage totals.
The ceiling counts model calls; the client may resend a call that failed in transit or with a retryable status up to two times, so a run stays bounded at three requests a call.
An interrupt (Ctrl-C) aborts the running calls and starts no queued call, and the command stops without a Note Labels file or a run record.
A call that has not started connecting, or is still connecting, does not send its request.
A request that is being written at the very instant of the interrupt can still go out.
A call waiting for its answer is closed.
The process can stay open a little longer only while a call waits before a resend, up to the wait the service asked for within the ten-minute call limit, or while it looks up the service's address; that call then ends without connecting or sending its request.
The answers that came back before the interrupt reach the cache, including those the command had not handled yet, so a rerun of `sort` does not send those notes again; only the answer it was handling at that moment can be sent again.
The pin must be on `opencode-go` or `claude-api`, the backends that give the model no tools; switching provider is a change of that entry alone.
On `claude-api`, the client refuses a request that mentions publishersweekly.com or carries a Publishers Marketplace deal logline: a batch that holds such a note is refused and its notes stay failures with that cause (`pw_text_not_permitted` or `pm_text_not_permitted`); `opencode-go` has no such refusal.

Dima decided on 2026-12-07 that the editor's notes may be sent to an outside model service.
The model input is the note text and the editor status of that decision, and nothing else: no Candidate ID, title, author, date, profile entry or Hard Rule.
The fair-testing rule is unchanged: nothing that scores or matches a book sees her note or decision about that book.
The labels reach no scorer or matcher input.

No reason takes effect anywhere.
Turning a reason into something that moves a book is PRD #895, and a reason becomes a Soft Preference only through `editorial-profile add` and the editor's confirmation.

## Exit codes and reason codes

| Exit | Meaning |
|---|---|
| 0 | Done. |
| 2 | Refused before any model call; prints `reason_code=<code>` and `error=<sentence>`. |
| 3 | Done with failures: rerun `sort` to retry them. Also when a recheck call failed (`recheck_failed=` counts its notes): the labels are kept; rerun `sort --recheck` for a full recheck. For `draft`, the call failed, the answer held no list of reasons, or no proposed reason was valid, and nothing was written; a single invalid, repeated or note-quoting reason (one that contains a whole note of 30 or more characters verbatim) is only dropped, with a `dropped_reason=` line. |
| 4 | Call ceiling reached: the labels made so far are kept; rerun `sort` for the rest. |

Reason codes: `no_corpus` (no export, an unreadable one, or one whose `decisions.jsonl` does not match its manifest's `records_sha256`: export it again), `corpus_dir_not_allowed`, `no_catalogue`, `catalogue_invalid` (with what is wrong, including a name or definition that contains, verbatim, a whole note of 30 or more characters; shorter notes are category words a reason's name may be), `draft_exists`, `draft_path_not_allowed` (a draft inside the repository but not directly under `configs/`), `draft_input_too_large`, `pin_invalid`, `pin_backend_not_allowed`, `no_labels` (report before any sort), `labels_incomplete` (report: the Note Labels do not match the run record of the last sort, which may have stopped midway; run `sort` again), `invalid_argument` (a negative `--recheck`, or one larger than a run allows).

# Running the Reason Catalogue command

Part of the [operator workflow](../current-weekly-operator-workflow.md).

This is a step-by-step guide for the Developer (Dima) who runs `./scripts/reason-catalogue` by hand.
The [contract](../agents/contracts/reason-catalogue.md) is the reference: how a note is judged, every reason code, what an interrupt does.
This guide follows a real run and links there for the details.

## 1. Where to run it

Run it on the development checkout, not on the run server.

- The decision corpus export, the labels, the cache and a draft are Git-ignored. They exist only on the machine that made them.
- The command writes no state and takes no run lock. It can run at any time, during a weekly run too.
- The run server needs nothing from this command. The committed catalogue, `configs/reason-catalogue.json`, reaches it with the code like any tracked file, and no part of the weekly run reads it.

## 2. What it needs first

**A model key.** `draft` and `sort` call the model of the `reason_catalogue` entry of `configs/codex-model-pin.json`.
Read the backend from that entry; it is `opencode-go` today.
The key file of each backend is described in [OpenCode Go backend](../weekly-runtime-budget.md#opencode-go-backend-issue-1065) and [Claude API backend](../weekly-runtime-budget.md#claude-api-backend-issue-1149).
`report` needs no key.

**A decision corpus export.** Make it on `main`, in a clean checkout: `git status` shows nothing.
A pull on another branch brings no new decisions, and the export would then quietly read an old state.
The weekly state is kept in SQLite on the server, so a development checkout first builds its own copy of the database from the committed state:

```
git pull --ff-only
./scripts/state-database rebuild --overwrite
```

On a checkout that has never built the database, run `./scripts/state-database rebuild` without `--overwrite`.
A rebuild takes a few seconds and loses nothing: the local database is a throwaway copy of the state in Git ([details](../state-store-cutover-runbook.md#other-machines)).
If the pull or the rebuild fails, stop there and do not export.
Then export:

```
./scripts/export-decision-corpus
```

It reads the weekly state and its history in Git at `HEAD`, and writes `decisions.jsonl` and `manifest.json` to `data/decision-corpus/<commit date>-<commit>/`.
The directory's name carries the commit it was made from, so you can see which state was exported.
It prints `export_dir=` and the record counts. A refusal prints `reason_code=` and exits 2; if no `export_dir=` line appears, stop, because `sort` would read the previous export without complaint.
Record fields: [Decision corpus](../editorial-memory/decision-corpus.md).

## 3. The usual run after new decisions

After the editor has made new decisions, pull, rebuild and export again (step 2), then:

```
./scripts/reason-catalogue sort
```

It reads the newest export under `data/decision-corpus/`, the one made most recently, and the catalogue `configs/reason-catalogue.json`, which is in the repository since #1408; no `--catalogue` is needed.
Labels are cached by note, catalogue version, prompt version and model pin.
The cache sits in `data/decision-corpus/reason-catalogue-cache/`, beside every export, so a new export reuses it: only new or changed notes are sent.

`report` reads the labels beside the newest export only. After an export into a new directory it refuses with `no_labels` until `sort` has run on it; an export of the same commit goes into the same directory, so `report` shows the earlier sort until `sort` runs again.

## 4. Reading the result

`sort` prints one line per figure. The ones to look at:

- `notes_labelled=`: the notes with text the command takes, one per book, so a note shared by two books counts twice; `reused=`, `labelled_this_run=` and `retried=` count distinct notes.
- `not_labelled=`: books whose decision has no note or only a bare refusal; they are never sent and are in no label file.
- `failures=`: notes with no usable label this run, counted like `notes_labelled=`. They are never cached.
- `retried=`: notes sent a second time in the same run, after failing in a call the model answered.
- `calls_made=` and `call_ceiling=`: model calls this run against the ceiling of 100.
- `spend_list_cost_usd=`: the cost the gateway reported for the run. It appears only when the gateway reports a cost.
- `result=`: printed only when the run did not end cleanly (`call_ceiling_reached`, `done_with_failures` or `recheck_failed`). A clean run prints no `result=` line and exits 0.

It also prints `labels_file=`, whose path shows which export it sorted, `report_file=`, and `recheck_*` lines after a recheck (step 7).

To read the report again later, with no model call:

```
./scripts/reason-catalogue report
```

`--json` prints the same content as JSON.
`sort` writes four files under `<export>/reason-catalogue/`: `note-labels.jsonl` (one label per book's note), `run.json` (the run record), `report.md` and `report.json`.

Each note the command takes (those counted in `notes_labelled=`) ends in one of four outcomes:

- **reasons**: at least one reason from the catalogue, backed by the note's own words.
- **no reason**: a note with text in which the model finds no reason.
- **unclear**: the model says the note is unreadable.
- **failure**: no usable answer for the note this run; rerun `sort` (step 6).

The full judging table and the failure causes are in [How a note is judged](../agents/contracts/reason-catalogue.md#how-a-note-is-judged).

## 5. Changing the reasons

There are two ways in.

- **A fresh proposal from the model:** `./scripts/reason-catalogue draft`.
  It sends the notes decided before 2026-11-01 in one call and writes `configs/reason-catalogue.draft.json`.
  It never overwrites a draft or a catalogue: if the draft exists, it refuses with `draft_exists`. Delete the old draft or move it out of the repository first.
- **Editing the current reasons:** copy `configs/reason-catalogue.json` to `configs/reason-catalogue.draft.json` and edit the copy.

Inside the repository a draft is accepted only directly under `configs/`, where Git ignores it. Try it against the notes:

```
./scripts/reason-catalogue sort --catalogue configs/reason-catalogue.draft.json
```

The catalogue version is a digest of the five fields of every reason (`id`, `group`, `name_en`, `name_ru`, `definition`).
A changed reason gives a new version, so every note is labelled again: a full sort (see the figures below).
The order of the reasons and any other key, such as the draft's `draft` block, do not count.
So saving the tried draft as `configs/reason-catalogue.json` with its reasons unchanged keeps the labels its sort made.

A sort of the draft writes its labels and report into the same `<export>/reason-catalogue/`, replacing those of the committed catalogue; `report` shows whichever sort ran last.
If you reject the draft, run plain `./scripts/reason-catalogue sort` to get the committed catalogue's report back.
The cache keeps the labels of every catalogue version, so that rerun sends only the notes it holds no label for under the committed catalogue: new or changed notes, and notes whose last label was a failure, because failures are never cached.
If the committed catalogue was never sorted on this machine, that rerun is a full, billed sort.

Before committing, read every name and definition yourself.
Each must describe its reason in the catalogue's own words and quote no note: the committed file is shared, and the notes are private.
The command's own check catches only a whole note copied in (step 8), not a phrase lifted from a longer one.

When the result is good, save the reasons as `configs/reason-catalogue.json` and commit it through the normal pull request from a development checkout.
Never leave an uncommitted catalogue in the run server's checkout: it blocks the weekly run.

## 6. When it stops early

- **Exit 3**, `result=done_with_failures`: some notes failed. Run `sort` again without `--recheck`; only the failed notes are sent. The recheck runs whenever the sort did not reach the ceiling and its answers are never cached, so add `--recheck` again only when you want a fresh, billed recheck.
  A rerun helps only when the cause was temporary. If the same notes fail again, read their causes in the report's Failures section first: a refusal repeats on every run.
  For example, on the `claude-api` backend a batch with Publishers Weekly or Publishers Marketplace text is refused (`pw_text_not_permitted`, `pm_text_not_permitted`) while the other batches are still billed ([contract](../agents/contracts/reason-catalogue.md#model-use-and-privacy)).
- **Exit 3**, `result=recheck_failed`: some rechecked notes got no usable second answer. The labels are kept; run `sort --recheck <n>` again for a full recheck.
- **Exit 4**, `result=call_ceiling_reached`: the run used its 100 calls, in the sort or in the recheck (step 7). The labels made so far are kept; run it again for the rest.
- **Exit 2**: refused before any model call. It prints `reason_code=` and `error=`; the codes are listed in [Exit codes and reason codes](../agents/contracts/reason-catalogue.md#exit-codes-and-reason-codes).

Ctrl-C is safe. The sort's answers that came back before the interrupt are cached, except the one the command was handling at that instant, which can be sent again; recheck answers are never cached.
An interrupt during the model calls writes no label file or run record, so `report` still shows the last finished sort, if there is one.
An interrupt while the results are being written can leave labels that do not match the run record; `report` then refuses with `labels_incomplete`, and running `sort` again repairs it.
The details are in [Model use and privacy](../agents/contracts/reason-catalogue.md#model-use-and-privacy).

## 7. How far to trust the labels

```
./scripts/reason-catalogue sort --recheck 100
```

After the normal sort it labels a sample of 100 labelled notes again, without the cache, and prints `recheck_compared=`, `recheck_agreement=` and `recheck_failed=`.
The sample is drawn from the distinct notes whose first label is not a failure, and holds at most `n` of them.
It is seeded (`--seed`, default 1351), so the same seed picks the same notes from the same set.
The recheck replaces no cached label, and it is not run when the sort reached the call ceiling.
The sort, its retry pass and the recheck share the 100 calls, so when the sort leaves too few, only part of the sample is rechecked.
The notes not sent appear only as `not_run` in the Recheck section of `report` (and `report.json`), not in `recheck_failed`; `recheck_compared` plus `recheck_failed` is then less than the sample, and the run ends with exit 4 and `result=call_ceiling_reached`.
For a full recheck run the same command again: the sort then reuses its cache and leaves the calls to the recheck.

A note agrees only when the second answer has the same outcome and exactly the same set of reason ids.
A note that gets one of its two reasons the second time counts as a miss.
So the measure is strict: a note can keep most of its reasons the second time and still count as a miss.
Counts per reason, over many notes, are steadier than single labels.

`recheck_agreement` is the agreeing notes divided by `recheck_compared`, the notes whose second answer was usable.
A note whose second label is a failure, whether its call failed or the model answered that one note badly, is counted in `recheck_failed` and left out of the ratio.
Read the three lines together: an agreement over a small `recheck_compared` says little.

## 8. Privacy

`note-labels.jsonl`, `report.md`, `report.json` and the cache hold the editor's notes verbatim.
They live in the Git-ignored `data/decision-corpus/`.
Never copy them, or a note from them, into a commit, an issue, a pull request or any other shared place.

The catalogue must hold no note text, and your own read before committing (step 5) is what keeps it out.
The command's check is only a limit: it refuses a catalogue whose name or definition contains a whole note of 30 or more characters (`catalogue_invalid`, see the [contract](../agents/contracts/reason-catalogue.md#exit-codes-and-reason-codes)).

## 9. Measured on 2026-12-08

These are observations from the real runs of that day, not limits.

- Corpus: 1,344 notes the command takes (`notes_labelled=1344`), 1,280 of them distinct, and 1,198 decisions not labelled (`not_labelled=1198`).
- A full sort of all of them: 65 calls, under an hour of wall time. Four calls run at once, so that is about three and a half minutes a call.
- `--recheck 100`: 5 more calls, about six minutes.
- List cost reported by the gateway for a full sort: between $0.73 (with the recheck) and $1.38 (without) on the same day.
  The gateway reports the cost itself, and the per-token rate differed between the two runs.
- With the 24-reason catalogue: 1,200 notes with at least one reason, 122 that state none, 22 unreadable, 0 failures; recheck agreement 0.75 on 100 notes.
- A weekly refresh: notes go 20 to a call. In the five weeks before this export the editor wrote 100 to 200 notes a week (the median over all 16 weeks of the corpus is 81), so a refresh is about five to ten calls.

# Night Replay of past nights (Issues #1359, #1360, #1361, #1363, #1364, #1365, #1366, #1367, #1368)

The command replays past nights on the code of the current checkout and says, night by night, whether each comes out as it did.
A night whose published start recorded a complete Run Tape is replayed whole from it (see "A taped night, replayed whole" below).
Any other night has its first half replayed from Git: finalization of the captured run and the MVP Pipeline, from the captured pages and the extraction results to the Scouting Candidates and Candidate History.
It is a Developer tool: run it when the Developer asks for it, or to check your own change to the pipeline before a merge.
It is not an editor workflow, and its results are not mentioned in normal editor output.

```
./scripts/replay-night <YYYY-MM-DD> [--first-half] [--keep-workdir] [--run-dir <dir>] [--config <path>] [--repository <path>]
./scripts/replay-night <FROM>..<TO> [--first-half] [--summary] [--jobs <N>] [--keep-workdir] [--run-dir <dir>] [--config <path>] [--repository <path>]
./scripts/replay-night --list [<YYYY-MM-DD> | <FROM>..<TO>] [--run-dir <dir>] [--config <path>] [--repository <path>]
```

- `<YYYY-MM-DD>` is one night's date, the `run_date` of its run summary.
- `<FROM>..<TO>` is a range of nights, both dates included: every night Git or a Run Tape holds whose date falls in it, oldest first. Leave `FROM` out for "from the first night" and `TO` out for "to the last night"; `..` is every night.
- `--list` lists the nights Git and the Run Tapes hold and how completely each can be replayed, without replaying any; with a date or a range, only those.
- `--first-half` replays only the first half of each night from Git, even a night that has a Run Tape.
- `--summary` prints, for a range, only the verdict lines and the summary, not the books that differ.
- `--jobs` is how many nights run at once, each in its own process; the default is one per core, at most the number of nights. With `--jobs 1` the nights run one after another in the command's own process.
- `--run-dir` is the run and state directory, relative to the repository; the default is `runs/current-weekly-pilot-russian`.
- `--config` is the weekly config, relative to the repository; the default is `configs/current-weekly-pilot-live.json`.
- `--repository` is the Git repository to read, whose `data/run-tapes/` holds the Run Tapes; the default is this checkout.
- `--keep-workdir` keeps the temporary directory of each night it replays and prints where it is.

## Which commit is a night

A night is a commit reachable from `HEAD` that has the subject of the run server's state update, changes the extraction worklist (`codex-extraction-worklist.json`) and carries the date in its `run-summary.json`.
Every night writes a new worklist at capture, so the commit that saves only the workflow log and a later feedback update of the same date are never the night.
When a date has several such commits (a second attempt, a restart), they are the date's starts: the last one is replayed, because it is the published result, and the listing and the verdict line say how many starts the date has.
All the nights are found with two Git calls, whatever the length of the history.

## The listing

`--list` prints one line per night: its date, its commit and how completely it can be replayed, then a line with the counts.

- `first half: complete`: Git holds everything the first half of the night needs.
- `first half: partial (not replayable: <sources>)`: the named sources' evidence is not in Git; the rest of the night can be replayed.
- `not replayable: <reason>`: the night cannot be replayed at all (the reasons are under "Verdicts").
- `(<N> starts in Git; the last is replayed)` follows when the date has several starts.

A taped night's line also says how it replays whole, after the first half or alone when Git holds no night of the date:

- `whole night: from Run Tape <tape> (<kind> start, published commit <commit>; holds <what>)`: the tape of the start that published the night's result (`first`, `second_attempt` or `restart_on_updated_code`), and the kinds of answer it holds (`model calls`, `web requests`, `saved results`); `; <N> starts taped` follows when the night had several.
- `whole night: not replayable: <reason>`: no start of the night published, or the published start's tape is incomplete; the night's first half is then replayed from Git.

A last line counts the taped nights and those that replay whole.

The listing reads Git, with one more Git call for all the listed nights, and the manifests of the Run Tapes, and runs no replay.
It checks that the weekly config exists at the night's commit, that the worklist is readable and not empty, that each of its sources declares a language, that no extraction outcome stops finalization, and that each source of the worklist has its Source Capture and its extraction artifact or pre-collected result in the night's tree.
A missing extraction artifact is not a gap when the night's own extraction outcome says the night had none either (`rejected` or `absent`): the replay then misses it as the night did.
The listing of one date neither Git nor a Run Tape holds says so, as `not replayable`.

## What the first half reads

Everything comes from Git, with `git archive`, `git show` and `git cat-file`, into a temporary directory outside the checkout, one per night:

- the state: the run directory as of the first parent of the night's commit;
- the evidence, from the night's own commit, laid over that state: the Source Captures, the extraction artifacts, the helper metadata, the worklist, the extraction outcomes, the pre-collected results, the seen ledgers of the passes, the source runs of capture and the workflow log, which holds the capture ledger;
- the configs: the `configs/` directory as of the night's commit.

The command never runs `git checkout` and never writes the checkout, its index or its refs.

## What the first half runs

Finalization and then the MVP Pipeline, in the night's temporary directory, the way the workflow's `finalize` and `pipeline` stages run them, with the night's date as the effective date.
The State Store is private to the night: on SQLite, a database built in the temporary directory from the committed JSON export; on JSON, the files in the temporary directory.
The backend is the one the state directory's marker, the environment or the config selects, as for a run.
The production database and its directory are never opened.
No run lock is claimed, no commit or push is made and no notice is sent, so a replay can run while a real night runs.
While the two stages run, every network connection, host name lookup and child process is refused and recorded.
An attempt ends that night's replay as an error that names it, even when the code swallowed the refusal, so a replay never makes a request or a model call.

A replay patches process-wide things (sockets, `subprocess.Popen`, environment variables), so the nights of a range never share a process: with more than one job, each night runs in a fresh worker process started for it alone.
The output does not depend on the number of jobs.
While a range runs, a progress line per finished night goes to standard error.
One night takes about a minute on the development machine; most of it is the pipeline and, on SQLite, building the private database.

## What the first half compares

The replay's own files are compared with the files the night committed, book by book, by identity key:

- `candidates`: how many Scouting Candidates the pipeline built with that identity, before suppression; a duplicate shows here;
- `disposition`: visible, dropped by the row cap, suppressed by Candidate History (with its reason), hidden by a Hard Rule (with the rule) or excluded;
- `exclusions`: the pipeline's exclusions of the book, with their reasons and sources;
- the candidate's `candidate_id`, `title`, `primary_authors`, `source_evidence`, `independent_signal_families`, `independent_signal_count` and `primary_signal`;
- in Candidate History (`history.` before the field): `candidate_id`, `title`, `primary_authors`, `first_seen_date`, `last_seen_date`, `last_material_change_date`, `source_evidence`, `earlier_source_names`, `independent_signal_families`, `independent_signal_count`, `primary_signal_strength`, `editor_status`, `editor_note` and `editor_decisions`.

Source evidence is compared by source, family, URLs, check date, signal type and strength and rank; its notes are not compared.

## What the first half does not compare

- Fields the later stages fill or change: descriptions, ISBNs, editions, work age, Russian editions, Ourhouse marks, Amazon marks, risk screening, scores, the priority label (the Soft Preferences judge it again after descriptions) and the Hard Rule marks in Candidate History.
- A book a later stage took out of the visible candidates. One that has an exclusion record although the pipeline kept it as a current candidate was excluded after descriptions (the pure-fiction exclusion of description enrichment); it counts as visible and that exclusion is not compared.
- A Hard Rule hide of a book the replay shows as visible. The hide after descriptions writes the same record as the pipeline's, so the two cannot be told apart; such a hide is accepted. A replay that hides a book the night showed, or hides it by another rule, is still a difference.
- The run summary, the source runs and metrics, the review and every other run artifact.
- The fields named in `VOLATILE_FIELDS` in `autoscout/night_replay.py`, the one declared list of fields the comparison ignores, each with its reason. It is empty: replayed on the code of its own day, the first half of every night of the real history came out identical (#1361), so no first-half field is non-repeatable.

## A part of a night that is not replayable

When the listing names sources of a night as not replayable, the night is still replayed and compared without them.
Their evidence items are left out on both sides, in the candidates, the exclusions and Candidate History.
A book whose only evidence comes from them is not compared.
A book that also has evidence of other sources is compared without the fields that follow from the whole set of its evidence: `candidates`, `title`, `primary_authors`, the signal families, count and primary signal, and in Candidate History the same and `last_material_change_date`, `earlier_source_names` and `primary_signal_strength`.
The row cap is not compared on such a night: visible and dropped by the row cap are accepted either way, because the left-out sources' books took places in the night's rows.
A book whose identity key a left-out source's mention decided can still show as a difference.

## A taped night, replayed whole (#1363)

A night whose published start has a complete Run Tape (see `docs/operator/run-tape.md`) is replayed whole, unless `--first-half` is given.

- The weekly workflow runs through its own entry, with the night's adapters made to replay: the no-op repository adapter, so no lock is claimed and no commit or push is made; a clock fixed at the date the night ran as, so dates in the review and freshness decisions come out as they did that night; a presentation that opens nothing; no code gate, no Stage 0 probe, no Run Tape of its own and no notice.
- Every model call is answered from the tape at the model client, the place the night recorded it, by its question; a question asked more than once gets its answers in the order recorded. No model runs and no process starts for a call.
- State and configs are a private copy from Git at the manifest's state commit, in a temporary directory outside the checkout, with the same private State Store as the first half; the directories a run keeps on the machine (the review cards, the Amazon list history, the Housedb cache) are moved into that directory.
- Every HTTP request made through Python's `http.client` (and so `urllib`), one to the local machine included, is answered from the tape's web tape (#1364), by the stage the asking thread is in and by its method, URL and body; a request asked more than once gets its answers in the order recorded, and nothing connects. The discovery endpoint is the one the night used, from the manifest's `replay_environment`, whatever the development machine's environment says.
- The Publishers Marketplace deals pass, the Publishers Weekly issue pass and the Kirkus pre-collection result are answered from their saved results (#1367) where the night received them: no pass runs, and the files the night's later stages read are put back into the replay's own checkout as the night left them, never anywhere else. A pass that failed, was partial, stale or missing on the night replays as the same outcome. A Kirkus result the pass's own timer produced before the night replays as a night that started no Kirkus pass.
- The Housedb pull, the Housedb catalogue check and the Amazon list history are answered from their saved results too (#1368). Whether the night's machine had Housedb comes from the tape: the replay never asks its own machine, never opens a tunnel and never contacts Housedb or Amazon. The Housedb cache goes back into the replay's own Housedb directory. The catalogue stage and the Amazon List Marks run on the replay's code with the night's lookups and history reads in place of Housedb and of the history file, so a change to what they decide shows. A skipped or failed stage replays as the same outcome.
- A saved result's files go back only into the replay's own directories: its private checkout and the Housedb, Amazon and review-card directories beside it. The replay never reads or writes those of the machine it runs on.
- Every other connection to another machine, every lookup of another machine's name and every child process is refused; another connection to the local machine is allowed.
- A request that failed on the night fails the same way in the replay (#1365): a web request raises the same exception at the same step (connecting, waiting for the answer or reading the body), and `urllib` wraps it as it did on the night; a model call that raised raises the same exception. A timeout is raised at once, never waited for. A failure is an answer, not a Tape Miss, so the Source Run Status and every later decision come out as they did. A supervised Codex extraction gets back what stopped it and its session, as the night had them.
- A web request the night did not send for a reason of the moment (#1422) is on the tape as the Web Door's decision: a cap used up, by the run or another process; a wait the caller could not afford (the enrichment transport's ceiling or time left, capture's allowance, before a first request, at a redirect hop or before a page run's next page); a page run's handoff not kept. The replay gives that request the night's failure at the same point, with the night's reason, without asking the tape for an answer and without its own clock, cap or view of other processes deciding; a request the night sent is never stopped there by such a check. Identical requests get the night's decisions in the night's order, sent and not sent alike. A tape recorded before #1422 keeps no decisions (its manifest's `web` has no `door_decisions`) and replays as before, where such a request is asked of the tape and ends in a Tape Miss. What is recorded and the older tapes' limits are in `docs/operator/web-door.md`, "In a Night Replay".
- A tape keeps no credential (#1366): each was removed when the night was recorded. A question is looked up after the same removal, so a request whose credential was removed is still answered. The replay never reads the credentials of the machine it runs on: for each credential the manifest says the night had, it sets a fixed placeholder (`autoscout-replay-<name>`) in its own environment and key files, and it leaves the others unset, only while the night replays.

- Time is the night's (#1369). Each thread of the replay has its own clock, and it moves to the time an answer it was given ended on the night, and to the time the night reached each stage announcement and workflow log entry (the manifest's `checkpoints`). A pause, a pacing wait or a retry back-off moves the clock on by the time asked and waits for nothing. The clock never moves backward, and an answer given to one thread, such as the Kirkus pass beside capture, never moves another thread's clock. So a stage that stopped at its time budget on the night stops at the same point, and a timeout is classed as it was on the night. A tape without checkpoints moves by its answers only. These stage budgets still read the system clock, so a replay never comes near them: extraction, ISBN completion, description enrichment, description adjudication, PM loglines, work age and the editorial-fit scores. A night that stopped one of them at its budget goes on in the replay, and is not replayable, naming the stage, as below.

A question the tape has no answer for is a Tape Miss.
It ends that night's replay at once, even when the code swallowed it, and never falls through to a real call or a guess.
A changed model request is a Tape Miss, and so is a web request the stage's cassette does not hold and the night's door decisions do not name, a read beyond the part of a body the night read, a web request at all when the tape holds no web requests, and a process.
So is a catalogue lookup of other Candidates than the night's, and a read of the Amazon list history the night did not make.

The result is compared with what the night published, read from Git at the published start's commit, by the gate's artifact parity comparer: `weekly-review.html`, `scouting-candidates.json`, `source-mentions.json` and the Candidate History export, byte for byte, with the fields of `VOLATILE_FIELDS` left out; and the run's outcome with the one in the manifest.
An artifact neither side has is not a difference.

A night is not replayable whole, with the reason, when the tape names no state commit, Git does not hold the state commit or the published commit (fetch them), the state commit has no weekly config, or the tape is refused (another format version) or damaged; when the published start taped only some stages (`taped only ...`); or when the tape holds web requests and VCR.py, the `tape` extra, is not installed (`its web tape cannot be read: run_tape_web_library_missing ...`).
It is also not replayable when the night's config has one of the three passes and the tape's manifest counts no saved result of it, naming each such pass (`holds no saved result of the Publishers Marketplace deals pass (pm-precollection)`), so a tape recorded before #1367 is never reported as `differs`; and when a pass's files would lie outside the replay's own directories.
A tape whose manifest counts no saved result of the Housedb pull, the Housedb catalogue check or the Amazon list history is not replayable too, naming the stage (`holds no saved result of the Amazon list history (amazon-lists)`); this is found when the replay reaches the stage, so a night that stopped before it still replays.
It is also not replayable when a stage that stopped at its time budget on the night goes on in the replay to ask a new model call or web request after every answer the night gave that stage, naming the stage and the question (`the night stopped stage capture at its time budget, and the replay did not stop it at the same point: it went on to ask ...`). The night spent time between its answers that the tape does not hold, so the replay cannot know where the budget ran out. Whether a stage stopped at its budget is read from the night's `workflow-log.json`, in each stage's own record of it: a count of what the stage clock never reached, such as `budget_exhausted` or `not_attempted_budget`, or a reason such as `capture budget exhausted after 150.0s`. A configured size such as `runtime_budget_seconds` and a count of zero are not a stop. A log entry of a stage that is not announced, such as `codex-main` or the editorial-fit scores, belongs to the stage announced when it was written. A new question earlier in such a stage, while the night's answers are not all given, is still a Tape Miss; a question that code added at the very end of such a stage gets this verdict too.
All but the last two are decided before the workflow runs. A saved result the manifest counts but the tape lost is a Tape Miss, `the saved result of <pass>`.
A night with a tape but no published start, or whose published start's tape is incomplete, has its first half replayed from Git when Git holds the night, and is not replayable otherwise.

## Verdicts, errors and exit codes

Each night ends with one verdict:

- `identical`: no compared field differs.
- `differs`: each book that differs is named with its title, authors and identity key, and under it each field with the night's value and the replay's, in identity-key order.
- `not replayable`, with the reason: Git holds no night of the date, the night's commit has no weekly config, its worklist cannot be read or is empty, its worklist has sources that declare no language (nights before #645, up to 2026-09-03), or its extraction outcomes are unfinished, so finalization cannot run; for a taped night, the reasons above. A gap in the evidence is never reported as `differs`.
- `tape miss`, for a taped night: `at stage <stage>: <question>`, the stage the run was in and the question the tape had no answer for: a model call's purpose, backend, model, effort, the start of its prompt and its input files; a web request's method and URL and its body's size; a pass's saved result; a connection's host and port; a host name; a process's program.

A Tape Miss question, a `not replayable` reason and an `error` line, its traceback included, carry no credential: a credential of the machine the replay runs on, and anything shaped like one, is removed from them before they are printed.

A taped night's `differs` names each compared artifact that differs, and the outcome when it differs, with the night's and the replay's.

`identical` and `differs` name the sources left out beside them, as `; not replayable: <sources>`.

A night whose replay fails is not a verdict and not a gap in the evidence: an exception on the current code, an attempt to reach outside the machine, a finalization failure the listing's checks did not foresee, a failed Git read of the night.
In a range it gets its own line, `error: <reason>`, with the full reason and any traceback on standard error, and the other nights of the range still run.
For a single date it is printed on standard error as a refusal, as before #1360, and no verdict is printed.

The output of a single date is its verdict line and, for `differs`, the books.
The output of a range is a verdict line per night in date order, then the books or artifacts of each night that differs in date order, then a summary line with the count of each verdict (`tape miss` only when some night was replayed from a Run Tape), of the errors and of the nights with sources left out.

| Code | Meaning |
|---|---|
| `0` | every night identical |
| `1` | some night differs |
| `2` | refusal to run (bad arguments, not a Git repository, an empty range, a temporary directory inside the checkout) or an error in some night |
| `3` | some night not replayable |
| `4` | some night had a Tape Miss |

When the nights of a range end differently, one code is returned, the first present in this order: `2`, then `1`, then `4`, then `3`, then `0`.
`--list` exits `0` when it lists, and `2` when it refuses (an empty range, not a Git repository).

## What `identical` means

`identical` means the current code gives the night the same result that the code of that night gave: the same first half for a night replayed from Git, the same compared artifacts for a night replayed from its Run Tape.
The same code on the same night's evidence gives the same first half: replayed from Git on the code of its own day, every night of the real history is `identical` (#1361).
So a `differs` on an old night comes from a change of the first half's behaviour made after that night, and is correct: the change is what the replay reports.
A deliberate change shows on every later-replayed night that holds the books it touches, the same books for the same reason on each, until the nights recorded after it.
To tell whether a difference is the change under test, replay the same nights on `main` first: a difference already there belongs to an earlier change.
A night whose sources declare no language is decided from the night's worklist, not by asking the current code; a failure of the current code on a night that declares them stays an error.

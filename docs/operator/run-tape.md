# Recording a night on a Run Tape (#1362, #1365, #1366, #1367, #1368, #1369, #1370)

A Run Tape is what one start of a night received from outside the process, kept so that the night can later be replayed offline.
This file covers the recording.
`./scripts/replay-night` replays a taped night whole from the tape of its published start, with every model call answered from the tape (#1363); its contract is `docs/agents/contracts/night-replay.md`.
A replay reads a tape from `data/run-tapes/` of the checkout it runs in, and Git there must hold the commits the manifest names.

With `"run_tape": {"record": true}` in the weekly config, each start of the weekly run records every model call it makes, with its answer, on a Run Tape.
The key is off by default: absent, `{}` or `{"record": false}`, nothing is written and nothing changes.
Since 2026-12-08 (#1371) the run server's nightly config, `configs/current-weekly-pilot-live.json`, sets `{"record": {"model": true, "web": ["isbn-completion"]}}`: every model call, and the web requests of ISBN completion only.
`configs/current-weekly-live.json` does not set it.
The full `{"record": true}` follows once the taped nights show the same outcomes as before.
The calls are recorded at the model client, so every stage and every backend is covered, the command-line ones included.
Each call is kept with its stage, its purpose, the time it was sent (UTC), how long its answer took, and the response file it left.
A tape is a directory under `data/run-tapes/` of the checkout, one per start of a night, named by the night's date, the start's UTC time and which start it is.
It is created on the first call, so a start that stops before any stage leaves none.
Its manifest holds the tape format version, the code commit, the state commit the night started from, a digest of the effective config, the model pins, the start time, which start it is (`first`, `second_attempt` or `restart_on_updated_code`, and whether it ran the last passing code), the calls per stage, and whether the tape is complete.
A start that dies leaves a tape that reads as incomplete, with every call recorded before it died.
Its final manifest also says how the start's run ended (`outcome`) and whether it produced the published result (`published`, with the state commit in `published_commit`).
A start that died, or whose result was not saved, says `published: false`, so the manifests of a night's starts show which start's tape produced what was published.
Each start keeps its own tape: a second attempt and a restart on updated code never write into the first start's tape.
The recorder cannot stop or change a night.
A failure of its own leaves the night untaped or the tape incomplete, and the workflow log gets a `run-tape` entry with the status `untaped` or `incomplete` and one of these reason codes: `run_tape_config_invalid`, `run_tape_directory_unwritable`, `run_tape_record_not_serialisable`, `run_tape_record_write_failed`, `run_tape_manifest_write_failed`, `run_tape_call_not_recorded` or `run_tape_recorder_failed`.
An unusable value, such as `{"record": "yes"}`, is reported by the config validator and leaves the night untaped with `run_tape_config_invalid`; the run goes on.
A failure to write the final manifest, after the run's commit, is not in the workflow log but one line in the run's journal (standard error), as described under "No secret on a tape": the tape then keeps its last manifest and reads as incomplete.

## Saved results of the passes (#1367)

Three passes are not traffic of the run process: the Publishers Marketplace deals pass and the Publishers Weekly issue pass read a mailbox, and a Kirkus pre-collection result can come from the pass's own timer before the night.
A taped night saves the result each of them gave it, at the place the workflow receives it, and a replay is fed that result there: no mailbox is read, no subscriber link followed and no site contacted.
A saved result is whether the pass ran in that start, the report it gave the workflow (a failed, partial, stale or missing outcome included) and the files of its machine-local directory that the rest of the night reads, as they were when the workflow received the result:

- PM: the deals result capture reads and, when `pm_logline_descriptions` is on, the logline description cache beside it; not the attempt record or the watermark, which only the next pass and the doctor read.
- PW: the issue result capture reads and the prepared descriptions file (`pw_descriptions_file`) when the config declares one; not the attempt record or the downloaded issues.
- Kirkus: the result capture reads and its attempt record, which names a failed refresh; when the night started no pass, they are what the timer left. Not the pass lock.

A file that was absent is saved as absent.
Each is counted in the manifest's calls per stage as `saved_result`, under the pass's stage name (`pm-precollection`, `pw-precollection`, `kirkus-precollection`).
A start resumed on the same operation starts no pass and saves no result.
A result that cannot be read or kept leaves the night as it was and the tape incomplete, with a `run-tape` entry of the status `incomplete` and the reason code `run_tape_result_not_saved`.

## The web tape (#1364)

The night's HTTP traffic is recorded on the same Run Tape, in its `web/` directory, beside the model calls: one tape directory per start, one manifest, one retention.
It needs VCR.py, the `tape` extra (`pip install -e ".[tape]"`, ADR 0027); without it a night that asks for web taping runs untaped, with the same result, and logs `run_tape_web_library_missing`.
The extra is installed by hand, on the run server too, before recording is turned on there (#1371); the code gate keeps an installed extra up to date but never adds one.
On a machine without it, `./scripts/check` skips the tests that need a whole Run Tape.
Each stage that sends web requests has its own cassette, `web/<stage>.json.gz`, a small compressed index; each request in it keeps its method, URL and body, the answer's status and headers, the time it was sent (UTC), the seconds until its headers and until its body ended, and whether the caller read the body to its end.
A response body is stored once, however often it was served, gzip-compressed under `web/bodies/`, named by its SHA-256.
Request headers are not kept, and a cookie's value never: a cookie the answer sets is kept as its name and the constant `taped-removed`.
Requests to the model providers' hosts (the Claude API, OpenCode Go, DeepSeek, OpenAI) are never on the web tape: those calls are on the tape as model calls, and their keys never come near a cassette.
The requests of four stages are never on the web tape either, even with `"record": true`: the Publishers Marketplace deals pass (`pm-precollection`) and the Publishers Weekly issue pass (`pw-precollection`), which read a mailbox and are replayed from their saved results, and the Housedb pre-collection (`housedb-precollection`) and the Housedb catalogue stage (`housedb-catalogue`), which read Ourhouse's database and are replayed from their saved results (#1368); on a cassette they would keep the PW subscriber link or Ourhouse's data for no use.
A request that is neither a model call through the model client nor one the web tape keeps is on no tape, so a replay that reaches it is a Tape Miss; the known case is the DeepSeek fallback of the PM logline descriptions, which calls a model provider's host without the model client.
The Kirkus pass runs on a thread of its own beside capture; its requests are on its own cassette (`kirkus-precollection`), and neither stage's requests land on the other's.
A replay answers the Kirkus pass, like those four stages, from its saved result, so it asks none of their web requests.
A web request the recorder could not record leaves the tape incomplete with `run_tape_web_request_not_recorded`; the request itself goes on as without a tape.
The Web Door's decisions not to send a request for a reason of the moment (#1422) are kept in `web/door-decisions.json.gz`, each with its stage, kind, cleaned URL and ordinal, where it stopped, when, and its failure; `docs/operator/web-door.md`, "In a Night Replay", says what they are and what a replay decides from them. A decision that cannot be recorded (a failure that would not come back the same, a file that cannot be written) leaves the tape incomplete with `run_tape_web_request_not_recorded`; a recorder that cannot be installed leaves the night untaped with the same reason, no tape begun, as the web tape's own failed install does. Either way the night goes on as without a tape.
The manifest says what is on the web tape (`web`: the library version, the cassettes, the requests, `door_decisions` the number of door refusals kept, the bodies and their stored bytes) and the discovery endpoint the night used (`replay_environment`), so a replay asks with the same URLs.

The recorder copies the bytes the caller reads, as it reads them, and reads nothing more: a fetcher's own size and deadline limits hold, and no network time is added.
On the development machine it adds about 0.4 ms a request and 35 ms for each megabyte of body read (compression, digest, writing), under 1 ms a request plus 50 ms a megabyte.
A night's web tape should take about 5 to 15 MB: the 62 pages captured on 2026-11-02 were 17.9 MB of HTML and 3.4 MB at the compression the tape uses, and the completion passes add smaller answers; the manifest's `web.body_bytes_stored` gives the real figure.

Which stages are taped is set per kind: `"record": true` tapes every model call and every web request, and `"record": {"model": true, "web": ["isbn-completion", "russian-edition-completion"]}` tapes every model call and only the named stages' web requests.
Each of `model` and `web` is `true`, `false` or a list of stage names, and a kind left out is not taped.
A start that taped only some stages names them in its manifest (`selection`) and is not replayed whole.

## Failures are on the tape too (#1365)

A request that failed on the night is kept like an answer, so a replay fails the same way.
A web request that raised keeps its question, when it was sent, how long it took, the failure and where it happened: while connecting and sending, while waiting for the answer, or while reading the body.
That covers a refused or dropped connection, a timeout, a name that does not resolve and a body cut off; an error status such as 503 is an ordinary answer.
VCR.py records only answers that came, so the recorder writes these entries into the stage's cassette itself, in the night's order.
A failure and a later answer to the same request stay in that order.
A model call that raised is kept the same way; a timeout, a refusal or a non-zero exit was already kept as the call's result.
A supervised Codex extraction also keeps what stopped it and its session, which decide what the night did next.
A failure is kept with its class, its arguments and its message; every text in it passes the same secret redaction as the rest of the run's output, and its bytes, such as the part of a body read before it was cut off, are cleaned of the known credentials like a body (#1366).
A failure that would not come back as the same failure is not kept: the night goes on unchanged and the tape is incomplete with `run_tape_web_request_not_recorded` or `run_tape_call_not_recorded`.
Tapes had format version 2 from #1365 and have version 3 since #1366, which cleans what a replay looks up; a replay refuses a tape of an older version.

## Saved results of Housedb and the Amazon list history (#1368)

Three more inputs are saved the same way, under their stage names:

- `housedb-precollection`: the report of the Housedb pull and the rights-request cache (`law-requests.json`) the marks stage reads after it.
- `housedb-catalogue`: the stage's report and the answers of its Housedb lookups: which Candidates it asked about, the window's outcome and each finding.
- `amazon-lists`: the stage's report and every read it made of the Amazon list history, with its answer. The history file itself is not saved: a night reads a small part of it.

Whether a night had Housedb is a fact of the machine, not of the config, so each start saves an answer wherever it reaches the stage, also "Housedb is not configured here", "skipped for want of run time" and a failure.
A start resumed on the same operation saves none, as for the other passes.

Saving a result costs the night the time to read its files and write them compressed, once per pass.
On the development machine an Housedb cache of 16,000 requests (about 11 MB) took 1.2 seconds and 2.9 MB of tape; the catalogue and the Amazon reads take a few kilobytes.
That is the bound: a result whose files hold more than 32 MB is not read and not saved, and the tape is incomplete with `run_tape_result_not_saved`.

## Time on the tape (#1369)

A replay answers in no time, so the tape also keeps the time the night spent.
Every answer already keeps when it was sent and how long it took.
The manifest also keeps `checkpoints`: each stage the night announced and each workflow log entry, with the seconds since the tape started.
A replay moves its clock to these times, so a stage that stopped at its time budget stops at the same point (see `docs/agents/contracts/night-replay.md`).
The recorder reads these times from the run's own clock, which outside a replay is the system clock, so recording changes nothing.
A checkpoint that cannot be kept leaves the tape incomplete with `run_tape_recorder_failed`, like any other recorder failure.
The format version does not change for this: a tape without checkpoints still replays, and its clock moves by its answers only.

## Retention

Old tapes are deleted automatically, so the run server's disk does not fill.
Two limits in the same object of the weekly config set how much is kept: `keep_nights`, the number of nights (sixty by default), and `keep_gigabytes`, the total size of everything under `data/run-tapes/` in gigabytes of 10^9 bytes (twenty by default, to be tuned once #1371 has measured a real night).
For example, `"run_tape": {"record": true, "keep_nights": 30, "keep_gigabytes": 10}`.
A night is all its starts: the first start, a second attempt and a restart on updated code count as one night and are kept or deleted together.
Pruning runs only in a start that records a tape, near the end of the run, just before the run's commit, so that its entry is in the published workflow log.
A start that stops before then prunes nothing; the next night that gets there does.
It deletes the oldest nights until both limits are met.
The night being recorded is never deleted, whatever the limits.
Anything under `data/run-tapes/` that is not a tape, such as a folder of the operator's or a symbolic link, is never deleted and never counted as a night, though its size counts; a symbolic link is never followed.
A night that removes older nights logs a `run-tape` entry with the status `pruned` and the dates it removed.
Pruning cannot stop or change a night.
A failure leaves the run result the same, keeps whatever it could not delete for the next night, and logs a `run-tape` entry with the status `prune_failed` and the reason code `run_tape_prune_list_failed` (the tape directory could not be read), `run_tape_prune_remove_failed` (a tape could not be deleted) or `run_tape_recorder_failed` (anything else).
An unusable limit, such as `{"keep_nights": 0}`, is reported by the config validator; the night is still taped, uses that limit's default, and logs a `run-tape` entry with the status `default_limits` and the reason code `run_tape_retention_invalid`.

## What a tape may contain, and moving one

A tape holds what the night received, so it may contain Publishers Marketplace deal text and Publishers Weekly issue text (the saved results of their passes) and Ourhouse's Housedb data: the rights requests with their private notes, and the catalogue findings.
Git ignores `data/run-tapes/`; the workflow never commits a tape, never sends one anywhere, and no command copies one off the run server.
Copying a tape to another machine is an explicit act of the operator, done by hand, never a side effect of any command.
A tape keeps no credential; the next section says how.

## No secret on a tape (#1366)

A credential is removed before anything reaches the tape; the request that goes out is never changed.
The credentials are the model keys (Claude API, OpenCode Go, DeepSeek, Exa), the extraction and search adapter keys, the Typesafe key, the PM mailbox app password, the Housedb token and the notice mail password, from the environment or from their key files, and any other environment variable whose name says it holds a token, secret, password or key.
The PW subscriber link the issue pass follows is removed the same way.
Their values are read into memory only, never written and never logged.

Removal works in two layers:

- by known value: every place on the tape a credential's value appears, raw or in its URL-quoted, JSON or HTML form, becomes `[removed:<name>]`, the name of the variable;
- by shape: what AutoScout sent (URLs, request bodies, model questions, the manifest) and the answers' headers lose anything shaped like a key, a bearer token or a `token=`, `password=` or `api_key=` value, the shapes AutoScout already removes before it saves an error (`autoscout/secret_redaction.py`).

Answer bodies, model answers, saved results and the bytes a failure keeps are cleaned by known value only.
Public pages carry token-shaped strings of their own (a site's public `apiKey=` in a script, for example), and removing those would change what a replay reads.
A body whose length changes keeps its true length in the answer's `Content-Length`.
The manifest names the credentials the night had (`credentials`), by name only.

After the run, just before the run's commit, the tape is scanned: every file for a known value, and the parts AutoScout sent and the answers' headers for a shape as well; the bytes a failure keeps in base64 are decoded and read for a known value.
A body the site sent gzip- or deflate-compressed is stored as it came, and the scan decodes that one layer, up to 128 MB, and reads it for a known value too; a body that does not decode is read as it is.
No request asks for brotli or zstd, so such a body is not expected; if a site sends one anyway, the scan cannot see inside it.
A tape the scan finds anything on is deleted, and the workflow log gets a `run-tape` entry with the status `deleted`, the reason code `run_tape_scan_finding`, and the file and the kind of finding (`known_value` or `pattern`), never the value.
A scan that cannot finish deletes the tape too, with `run_tape_scan_failed`.
A tape that cannot be deleted is reported with the status `delete_failed` and the reason code `run_tape_delete_failed`; it may still hold what the scan found, so remove that tape's directory under `data/run-tapes/` by hand.
The night's result is the same either way.
A start that stops early is scanned then; a start that dies with an exception is scanned and its tape deleted when the recorder closes.
The final manifest, written after the commit, is scanned when the recorder closes too.
What the recorder reports as it closes comes after the commit, so it is not in the workflow log: each problem is one line in the run's journal (standard error), such as `run-tape: deleted run_tape_scan_finding {"file": "manifest.json", "found": "pattern"}`, never a value.

On the development machine removal adds about 5 ms for each megabyte of body and well under 1 ms a request, and reads nothing more of an answer than the caller reads.
Scanning a tape of 17 MB (a web tape of 1,800 requests, 400 model calls and an 11 MB Housedb cache) took about one second.

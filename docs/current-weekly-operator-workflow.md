# Current Weekly Operator Workflow

The operator workflow is split by topic into the files under `docs/operator/` (#1132).
Read the one file for the task at hand; each is complete on its topic.
New operator text goes into the file of its topic, and `./scripts/check` keeps every file under its line limit.

| Topic | Read it when |
|---|---|
| [The editor's one-request path](operator/one-request-path.md) | The editor asks for the weekly search; auto-completion after a run, retries, editor output and review format, earlier editions, identity correction, description enrichment. |
| [The run server and the State Store](operator/run-server.md) | Installing or changing the search adapter, the nightly timers, or the gate on new code; converting Candidate History or switching the State Store backend. |
| [Recording a night on a Run Tape](operator/run-tape.md) | Switching the recording of a night's model calls on or off in the weekly config; where a tape lives, what its manifest says, which start of a night published, how old tapes are deleted, what a tape may contain and how one is moved, and the reason codes a recorder or pruning failure logs. |
| [OpenCode on the run server](operator/opencode.md) | Installing OpenCode for description adjudication, its login and the Exa key; putting AutoScout's own copy of the binary in place and replacing it after a new version is verified. |
| [The server's Python and its `.venv`](operator/server-python.md) | Building, rebuilding or rolling back the production `.venv` with `./scripts/setup-venv`; why the system Python's OpenSSL is refused by edge-protected sources; the TLS client check and the client stack in refusals. |
| [The editor's review page](operator/review-page.md) | Installing, checking or switching off the review page on the run server, its public address behind a password, or changing that password. |
| [Doctor diagnostics](operator/doctor.md) | The editor asks why AutoScout is blocked or what state it is in; local repairs and authorized recovery. |
| [Escalation, editor authority and the handoff to Dima](operator/escalation-and-handoff.md) | Classifying an interaction as learning, a technical request or an escalation; what the editor may decide alone; diagnosing a failed run and handing it to Dima. |
| [Capture, replay and extraction](operator/capture-and-extraction.md) | Running the pipeline step by step; config files, live capture, Codex extraction, replay, artifact checks, the Codex/API boundary and API-backed extraction. |
| [Review, feedback and the Editorial Taste Profile](operator/review-and-feedback.md) | The editor returns a review or gives feedback on a book; previewing and confirming feedback and profile entries. |
| [Source proposals, probes and source health](operator/sources.md) | Proposing, probing or discovering sources; the quick source health check; the monthly source discovery nudge. |
| [Page categories of a source](operator/page-categories.md) | Collecting only some categories of a page; hiding the stored cards of the others. |
| [Pre-collection passes and field completion](operator/pre-collection.md) | The Kirkus, Publishers Marketplace and Publishers Weekly passes; filling ISBNs, recording original editions and the age of each work. |
| [The Amazon Best Sellers list pass](operator/amazon-lists.md) | Reading the amazon.com Best Sellers lists into the Amazon list history by hand; the weekly schedule, the refusal rule, where the history lives; the weekly run's offline stage that writes the Amazon List Mark. |
| [The Web Door across processes](operator/web-door.md) | A hand-started pass or probe waits for a night's request to the same host; Amazon or PW refused on a machine that is not the run server; where the door's files live, what they hold, and that deleting them between runs is safe; the machine's role and its override for one command. |
| [The booksellers' portal](operator/bookseller-portal.md) | CEGAL's permission for todostuslibros.com and its conditions, the weekly and first-load ceilings, the ledger and the switch. |
| [Editorial-fit scoring](operator/editorial-fit.md) | The fit score in the review, the shadow scoring stage and its report. |
| [Housedb, Ourhouse's database](operator/housedb.md) | Setting up the Housedb token and the Ourhouse tunnel, checking read-only access to Housedb, the conflict with the editor's tunnel. |
| [Running the Reason Catalogue command](operator/reason-catalogue.md) | Sorting the editor's notes into her reasons by hand: the decision corpus export, a sort after new decisions, reading the report, changing the reasons, a run that stops early, the recheck, privacy, measured cost. |

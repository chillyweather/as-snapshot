# The Web Door across processes (#1391)

Every request AutoScout's own code sends to a web host goes through the Web Door (`autoscout/web_door.py`, ADR 0028).
For a host with an entry in the Host Policy (`configs/host-policy.json`) the door keeps the entry's rules across every process on the machine, not only inside one.
Two machines are not paced against each other.

## What the door keeps across processes

For each Host Policy entry:

- **One pause.** A request starts no sooner than the pause after the previous request to the entry finished, whichever process sent it. A request is recorded when it starts and again when it finishes, so a process killed while its request is in flight (SIGKILL, or a systemd stop) leaves its start time, and the next process waits the pause from it. After another process's request the pause is the largest of the delay this caller declares, the delay that request declared, and the entry's `min_delay_seconds`. Between one process's own requests nothing changes.
- **One request at a time.** While one process has a request to the entry in flight, the others wait.
- **The lease.** While a page run holds an entry (Kirkus best-of pages, for example), other processes' requests to it wait until the run ends, then the larger delay from its last request. A lease with a bounded handoff fails by name (`HostHandoffError`) when another process keeps the entry past that bound.
- **The cap.** An entry's cap (Amazon: 4 requests in 900 seconds) counts every process's requests, redirect hops included. Once it is used up, the request is refused by name (`cap_used_up`) before any connection.
- **A redirect hop waits the pause (#1421).** A hop inside an entry with a pause waits it before it is sent: the larger of the entry's `min_delay_seconds` and the caller's declared delay, counted from the end of the request that answered with the redirect. So Kirkus waits 10 seconds before a hop inside Kirkus, and Amazon 90 seconds before a hop from `amazon.com` to another `amazon.com` page or to `amazon.de`. A hop to a host without an entry, or into an entry whose `min_delay_seconds` is 0, is sent at once, whatever the caller declared; a later hop back into the entry waits only what is left of the pause since the entry's last request. A hop refused by the door's own checks (a refused host, another entry, loopback) or by the caller's own hop check costs no wait; a hop the cap refuses is refused after its wait, because the cap's window can free a slot during it. The hop's wait is the caller's, so its limits apply: a caller that cannot pay the wait sends nothing more, and the outcome says that the first request was sent. Across processes the entry stays held through the hop, and the record left afterwards is the end of the last request sent: the hop's, or, when the hop's wait was refused, the time the admission ended, just after the request before it.

Every wait uses the caller's own wait, so a pass that runs against a deadline still stops at it, and then sends nothing.
A process that dies while it waits or holds an entry blocks nobody: the locks are the kernel's and go with the process.
A process that is stopped but alive (Ctrl-Z on a hand-started command) keeps its hold: a caller with a deadline stops at it, one without waits until the process is resumed or ended.
A request that was never sent leaves nothing behind for other processes. Within its own process an admission entered and left without sending still counts as the entry's last request, as before #1391.

Hosts with no entry, and this machine's own addresses (loopback), are paced inside each process only, as before, and create no file.

## Who sends through the door

Since #1392 this includes the enrichment transport, which serves description enrichment, description adjudication, ISBN completion, work age, original-edition completion with the library catalogues, and the bookseller portal.
Each page request gets its own owner, so two stages that ask Open Library keep one pause between them.
The search adapter's calls are not page reads: one discovery provider uses one owner for all its calls, so its workers' calls to an adapter host without an entry are neither paced nor kept one at a time.
One request of the transport waits at most 12 seconds in the door in all, 30 seconds in adjudication; the page is skipped (`host_wait_too_long`) when the next wait would pass that, which for a request queued behind another worker's comes after up to that much polling. Nothing is sent when that wait comes before the page's first request; at a redirect hop the first request was sent (below).
A page the door refuses is skipped by name and never sent; each stage records the refusal as described in its own document.
A redirect hop's wait (#1421) counts towards the same ceiling as any other wait of the request. A Kirkus evidence page that redirects inside Kirkus waits 10 seconds for its hop: read when the host was idle (10 seconds), and in adjudication after a full pause (20 seconds of 30), but skipped by name (`host_wait_too_long`) in the grounded stage when it first waited Kirkus's pause too (20 seconds of 12). An Amazon evidence page that redirects is always skipped at the hop (90 seconds). A page skipped at a hop had its first request sent: its fetch slot is not given back.
While a request waits at its hop it keeps the entry, so another worker's request to the entry queues behind the request, its hop's pause and the hop. With Kirkus's 10 seconds and the grounded stage's 12-second ceiling, a second worker's Kirkus page that arrives while the first waits at its hop is skipped by name (`host_wait_too_long`) with nothing sent when more than about 2 seconds of that wait remain as it arrives (the rest of the wait and Kirkus's 10 seconds after the hop pass 12 seconds), where before #1421 it was read; one that arrives later is still read. Likewise one admission can now hold an entry for its requests plus one pause per hop, while a page run's bounded handoff allows one request allowance plus one delay, so a page run that arrives meanwhile can fail as host busy (`list_page_host_busy`).

Since #1393 the capture's shared page fetch, the Nonfiction.fr, NPR and BookPage collectors, the annual-rollover check and the source probe send through the door too; the collectors' package has no `urlopen` left.
One source fetch is one owner. A source whose host has no entry sends the same requests with no wait, as before.
A wait the door asks for is paid from the source's capture allowance: when it would not fit, the attempt fails by name (`host_wait_exceeds_allowance`) with nothing more sent. Since #1395 the capture's retry pass retries it as it retries a source that ran out of its allowance (`capture_deadline`), for the sources that reach that pass (Nonfiction.fr's collector does not, as before); a source on an entry with a cap is still never retried.
A redirect hop's wait inside an entry (#1421) is paid from the same allowance and fails the same way when it does not fit; after the wait the hop's socket timeout is narrowed to the time the source has left. The probe waits a hop's pause with its own pause.
A capture source the door refuses fails as `web_door_refused`, naming the reason code and entry; the weekly result names it among the source problems.
Amazon Charts falls under the `amazon` entry: its two requests (landing page, dated chart) are 90 seconds apart, the second source's after the first's, and each source's allowance is raised by that one delay.
Neither request follows a redirect: a redirect answer fails the source as `wrong_target` with nothing more sent.
A source starts only with room in the cap for both requests; without it, as on a development machine, it fails by name with nothing sent.
A source on an entry with a cap is never retried by the capture's retry pass, and once Amazon refused one Amazon Charts source (a block, a bot check, HTTP 429 or 503) the other is not attempted in that capture (`host_refused_earlier`); a timeout stops nothing.
Since #1395 the capture hosts that took several requests with no pause have entries too, each a whole domain so that a redirect between its hosts stays inside it: `perlentaucher` (the index and up to 8 daily pages), `nonfiction-fr` (the feed and up to 12 review pages), `cuspide` (the list and up to 100 product pages), `yes24` (the list and up to 24 product pages) and `bookinfo` (retired; its robots file must be read before it is switched on again). None of the four robots files read on 2026-12-09 asks for a delay (BookInfo's was not read), so each entry keeps AutoScout's default of 1 second, the pause the description enrichment and `./scripts/read-page` keep for a host that asks for nothing. The source sends as before; the door waits the second from the end of one request to the start of the next, with the capture's own wait, and the source's allowance grows by one second per request after its first (`docs/weekly-runtime-budget.md`). A capture request ends when its caller has read the body and closed the response, so the pause runs from the end of the body, on these entries and on Amazon's; a response a collector leaves open is closed when the source's attempt ends. A redirect hop inside one of these entries waits the second too, paid from the allowance but not budgeted (about 12 seconds at most for Nonfiction.fr, 11 for Cúspide). `./scripts/check-sources` runs the same capture, so it takes about two minutes longer. A wait the allowance cannot pay fails the source as `host_wait_exceeds_allowance`, never a detail page's tolerated failure. A night recorded before #1395 replays with the second between these requests on the virtual clock and no Tape Miss.
A detail page the door refuses loses only its row, within the source's failed-page budget; with no budget declared the source fails as before. A Nonfiction.fr review page the door refuses drops only its item (`review_page_refused_by_web_door`), and the feed's other items are kept.
The model call of agent extraction is not a page read and stays outside the door, on its own opener.

Since #1394 the last page openers send through the door too: the Russian-edition lookups, the DNB author lookup (`./scripts/check-isbn-author`) and the PW issue fetch.
No page fetch or catalogue lookup is left outside it: the gate's stake (`tests/test_web_door_stake.py`) has no group of modules "not yet through the Web Door", and allowlists only traffic that stays outside for a stated reason (model backends, the search vendor, Housedb, the mailbox, mail, the egress proxy and the replay and tape machinery).

- **The Russian-edition completion and the weekly Russian-edition check** keep the pauses the completion kept, now read from the Host Policy: LiveLib 6 seconds, Wikidata 7, LitRes 1 (its website and its API). Each pause now runs from the end of one request to the start of the next, as the door counts it, and the completion's own pacing counts it the same way, so in a pass alone on the machine the door has nothing more to wait and each request keeps its whole timeout. The weekly check's LitRes search, which had no pause, now waits LitRes's second too, after any caller. The State Library's entry asks no pause, so a lookup declares its own second, from the end of one lookup to the next lookup's first page; its search page and the search that follows it share one cookie session, handed to the door as the session's cookie handler for each request and each redirect hop, and the search waits nothing more. Book24 has no Host Policy entry (adding one needs a reading of its robots file) and keeps no pause. Redirects are followed as before, each hop checked by the door and, inside LiveLib, Wikidata or LitRes, after its pause. A door wait comes out of the request's own timeout: a wait that does not fit (another process holds the entry) fails that request by name, as a request that timed out would; the socket timeout is what the wait left. When the refused wait is the first request's, nothing is sent; when it is a hop's (the page redirected inside its entry and the pause no longer fits in the time left), the first request went out and the lookup counts as made. A lookup with nothing sent, refused by the door or by its first wait, is a failed answer for the book and the source, but not a request made: it takes no slot of the LiveLib ceiling and dates no LiveLib search. A lookup that failed after its first request went out, on a refused hop or on the way back, is a request made. A pass whose budget cannot pay the pause stops before the request, as before. That refusal is a decision of the moment (#1422), so a taped night's replay gives it back.
- **The DNB author lookup** is one request per command, with no redirect followed. DNB has no Host Policy entry, so the door adds no pause.
- **The PW issue fetch** keeps its own check of hosts and paths: a link or a redirect outside them is refused as `pw_subscriber_link_rejected` before anything is sent for it, and a refused link is never retried. The three PW hosts are three Host Policy entries, and the tracker link redirects from one to the next, which the door refuses inside one admission. So the fetch follows each hop itself, as its own request through the door, after its own check: the door then applies that hop's entry, the run-server-only flag included, and the pass's cookie jar goes with every request. The fetch stops a redirect chain as urllib does, at a URL already reached 4 times or after 10 distinct hop URLs, as `pw_download_failed`. A hop the door refuses fails the issue as `pw_web_door_refused` and stops the pass, since the Host Policy refuses every issue the same way; the issue is retried by a later pass.

## An agent's own requests (#1396)

The door covers the requests AutoScout's code sends; an agent's own `curl` from a terminal is outside it, and both recorded incidents were of that kind (Aladin on 2026-11-29, twelve Amazon requests on 2026-12-04).

**The read command.** `./scripts/read-page <url>` reads one page through the door: one GET, the collector's user agent, redirects checked as the door checks them, no retry, no state written (`docs/agents/contracts/read-page.md`). A candidate source is judged with `./scripts/probe-source` instead.

**The hook.** Before every shell command of an agent session, `scripts/agent-hooks/stop-host-policy-fetch` runs `autoscout/shell_fetch_guard.py` on the command's text. It finds each network program in command position (`curl`, `wget`, `wget2`, `http` and `https` of HTTPie, `xh`, `xhs`, `aria2c`, `lynx`, `w3m`, `links`, `elinks`), through `sudo`, `env`, `timeout`, `nice`, `xargs`, `time`, `command`, `uv run`, `parallel`, a full path, `;`, `&&`, `||`, pipes, subshells, a function body, `$(…)`, backticks, `bash -c` and a shell fed a heredoc, and reads the URLs and bare hosts among its arguments (`user@host` read as its host; a word ending in a known file extension such as `amazon.html` is a file, but one with another extension is read as a host, so `lynx -dump amazon.md` is stopped and `lynx -dump ./amazon.md` is not). A command inside a substitution is read too, in an array assignment as well (`files=($(curl …))`).

A variable in a target takes every value the same command line gives it, from a `for NAME in …` loop or a `NAME=…` (or `+=`) assignment, after `do`, `then`, `{`, `time` or a function's name as well; it reads any value the variable is given on the line, not the last one, so `URL=https://www.kirkusreviews.com/x; ./scripts/read-page "$URL"; URL=https://example.org/y; curl "$URL"` is stopped. A value with spaces also counts word by word, as the shell splits an unquoted `$TLDS`, and braces are expanded as curl expands them. Around a value the line does not give, the literal labels are looked up (`www.amazon.$tld` is Amazon), and the stop says the host is not written out in full and names every entry it may be in (`$sub.npr.org` may be `npr-www` or `npr-apps`). Each host is looked up with the Host Policy loader the door uses, in the checkout the hook lives in:

- a host whose entry refuses AutoScout: stopped, with the entry's basis, and told not to fetch it another way;
- a host with an allowed entry: stopped, and pointed at `./scripts/read-page` (or the probe), and at the run server for a run-server-only entry;
- a host without an entry, and a command that only mentions a host in text (an `echo`, a `grep` pattern, a comment, a commit message, an issue body, a heredoc): runs.

A command it cannot read as shell (an unbalanced quote or bracket, or substitutions nested more than 100 deep) is stopped only when its text names a network program and a host with an entry. So is a command past the caps on values: a target standing for more than 64 texts, a command for more than 1,024 in all, or a word with more than 32 expansions and brace groups; the texts are not made one by one past a cap, since their number grows as a product. A Host Policy that cannot be loaded, no Python interpreter, or any other failure of the check lets the command run, with one warning line: a broken table already fails the gate and Stage 0. The hook takes about 60 ms per command, 80 ms when the command names a network program.

It is a guard for a well-meaning agent, not a security boundary. It does not see:

- a script or program that sends a request itself (a script file, `python -c` with `urllib` or `requests`);
- a value the command line does not show (`u=$(grep … file)`, `curl "$(cat url.txt)"`, `xargs curl < urls.txt`, `curl -K file`, a variable set by an earlier command, `while read u; do curl "$u"; done <<< URL`);
- a transformed value (`"${U%/}"`, `"${URL:-https://…}"`), a function argument or positional parameter (`f() { curl "$1"; }; f URL`), or a value given only to another program's environment (`env U=URL bash -c 'curl "$U"'`);
- a program held in a variable (`CURL=curl; $CURL URL`, `cmd="curl URL"; $cmd`);
- a command fed to a shell on stdin (`… | bash`) or run by another program (`find … -exec curl`);
- a program started by the shell's `exec` (the model-client stake of #1018 keeps that word out of package code);
- a request through another machine (`ssh host 'curl …'`).

**Where it runs.** The guard covers Claude Code sessions. Claude Code reads `.claude/settings.json` (a `PreToolUse` hook on `Bash`), committed, so every checkout and worktree has it. It loads project hooks only from the `.claude/` of the directory the session starts in, so a session started in a subdirectory of the checkout is not guarded. The wrapper script is harness-neutral.

Codex sessions are guarded by `.codex/hooks.json` (the same `PreToolUse` hook on `Bash`, from the checkout's root by `git rev-parse --show-toplevel`). Codex loads it only in a trusted project, and runs it only after the hook itself is trusted: open `/hooks` in Codex and trust it, once per machine and per checkout path (each worktree on its own, since Codex records the trust by the file's path and hash), and again after any change to the file. Until then Codex starts the session with a warning that a project hook needs review in `/hooks`, and runs every command unguarded.

## In a Night Replay

A replay (`./scripts/replay-night`) reads and writes no file of the door, checks and records no machine role, and counts no request.
The rest of the door still applies in the replay, on the replay's virtual clock: the pauses, the one-request-at-a-time rule and the refused hosts; for a tape recorded before #1422, also the cap within the replay's process (below).
A request the door refused for its table (a refused host or path, a redirect into another entry or to loopback) is refused again by the replay's own table, so a change to the Host Policy shows in the replay.

**What the night records (#1422).** Some requests are not sent for a reason of the moment: the cap was used up, by this process or another (`cap_used_up`, at an admission, at a hop, or when an Amazon Charts source finds no room for its two requests); the caller's wait refused a pause it could not afford (the transport's `host_wait_too_long` and `host_wait_exceeds_budget`, capture's `host_wait_exceeds_allowance`, a page run's allowance or the stage's deadline, before a first request, at a redirect hop, or before a page run's next page); a page run could not have its host within its bounded handoff (`HostHandoffError`, `host_busy`, `list_page_host_busy`); the door's files could not be used (`web_door_state_unavailable`).
A replay cannot decide these again: it waits on a virtual clock and sees no other process.
So, while a night's web tape records, the door counts its decisions per stage, kind (an admission, a lease, a check of room in the cap, a page run's pause) and URL, and keeps each request it did not let through in `web/door-decisions.json.gz` of the Run Tape: which one it was, where it stopped (before anything was sent, or before which request, a hop when requests were sent before it), when, and the failure it raised.
The URL is cleaned as a web question on the tape is, and the failure as a failure on a cassette is: no credential and no page content.
The manifest's `web` field counts them in `door_decisions`.

**What a replay decides from the tape.** A replay of a tape whose manifest has `door_decisions` gives the door the night's decisions, counted the same way, so identical requests get them in the night's order, sent and not sent alike: a URL the night skipped once and read later is skipped, then read.
A request the night did not send raises the night's failure at the same point, with the night's reason, without asking the tape for an answer, without waiting, and with the replay's clock moved to when the night decided.
A request the night sent is never stopped by a check of the moment in the replay: a refused wait is ignored, the cap is not checked and a lease has no bound, so the request asks the tape.
A request the tape holds neither an answer nor a recorded decision for is still a Tape Miss.
Only a refusal of the moment is a decision: the door's own, or a wait's refusal whose class carries the marker of `autoscout/door_decisions.py` or that was marked as one. Any other exception a wait raises, a programming error say, is not recorded on the night and is raised in the replay too, so the tape never hides it; a refusal nobody marked asks the tape in the replay and ends in a Tape Miss. The enrichment transport's wait refusing because the candidate's time is gone (`candidate_budget_exhausted`) is one, as its `host_wait_exceeds_budget` is. The other budget stops of a candidate or a stage are not decisions: such a night's replay ends in a Tape Miss, or in the Night Replay contract's verdict for a stage stopped at its budget when that stage had been given all its answers.

The design has limits:

- Decisions are keyed by stage, kind and cleaned URL, without the request's method or body.
- Changed code that adds or removes a decision point for the same URL in a stage shifts the count, so the night's refusal can land on another request of that URL: a difference from the night or a Tape Miss, never a real request.
- Two threads that ask the same URL in one stage get the night's decisions in the order they arrive in the replay.
- A recorded decision the replay never reaches is silent.

A replay checks no role, so a `run_server_only` refusal is not among the decisions: such a refusal happens only on a machine that is not the run server, which records no nights.

**A tape recorded before #1422** has no `door_decisions`, and its replay decides as before:

- The transport's ceiling on one request's wait is not applied: each worker thread has its own virtual clock, so a thread behind another by more than the ceiling would otherwise skip a page its night read. So a tape recorded before #1392 can replay differently where its night read Amazon or refused-host evidence pages: the replay skips those pages by name instead of asking the tape.
- A page the night skipped at the ceiling before its first request, or that a queued worker skipped, is waited for on the replay's clock and asked of the tape: a Tape Miss. With less time left than the wait it is skipped as `host_wait_exceeds_budget`, not the night's `host_wait_too_long`.
- The cap, and an Amazon Charts source's check for room for both of its requests, count only the replay's own requests: a night whose source was refused because another process (the 00:40 list pass) had used the cap asks the tape for that source's request, a Tape Miss.
- A redirect hop inside an entry waits the entry's pause on the virtual clock (#1421) and then asks the tape for the hop. A night recorded since #1421 that skipped a page at its hop for the ceiling holds no answer for the hop: with more time left than the hop's wait the replay ends there in a Tape Miss, otherwise it skips the page at the hop as `host_wait_exceeds_budget`.
- A tape recorded before #1421 holds the hop's answer, the night having sent it at once, and replays: the virtual time between the request and its hop differs from the night by the pause, which may shift the times later requests are paced from. Except where the time left for the candidate is not more than the hop's wait: the replay then skips the page at the hop as `host_wait_exceeds_budget`, a named difference from the night, not a Tape Miss.

A replay keeps, in process, the rule that once Amazon refused one Amazon Charts source the other is not attempted in that capture (#1393): a night recorded since then replays as it ran, the refusal coming from the tape and the other source never asked for. A night recorded before it, where the other source was fetched after the refusal, replays with that source failing as `host_refused_earlier` instead of asking the tape: a named difference from the night, never a Tape Miss.
A wait for a host another worker holds takes at least a short real time per poll (`HOST_POLL_REAL_SECONDS`, 0.05 s) and ends as soon as that host is released (a release of another host does not end it), so a worker in a replay waits about the host's pause, not thousands of virtual seconds.

## What a hand-started command now waits for

A hand-started pass, probe or source check waits for a running night's request to the same entry, and for the night's page run on it.
For example, `./scripts/collect-kirkus` started during the night's Kirkus capture waits for the capture's page run and then Kirkus's 10 seconds (or the larger declared delay).
A hand-started Amazon list pass waits 90 seconds after any other Amazon request on the machine, and counts toward the same cap.
Each wait is paid for by the pass's own time allowance; a pass that runs out of time stops as it always has.

## Where the files live

In `AUTOSCOUT_WEB_DOOR_DIR`, by default `~/.local/state/autoscout/web-door/`, beside the scheduled wrapper's logs and never inside the checkout.
The directory is created with mode 0700 and each file with mode 0600.

| File | What it holds |
|---|---|
| `<entry>.json` | The entry's last request (when it started or, once it ended, finished; its declared delay; the process that sent it), the process holding the entry and its declared delay, and the cap's requests in the current window. Replaced whole through a temporary file that is synced and then renamed, so a killed process or a power loss leaves the previous state. |
| `<entry>.lock` | A lock held only while a process reads and writes the `.json` file. Always empty. |
| `<entry>.hold` | A lock held while a process has a request to the entry in flight or holds its lease. Always empty. |
| `machine-role` | The machine's role, `run-server` or `development` (below). |

Times in the files are wall-clock times, which every process shares.
A time recorded later than now (after the clock was set back) is read as now and written back as now: it makes a process wait at most one pause and keeps a cap request counted at most one window from now.
A `.json` file that does not parse, is of another format version, or holds a number out of bounds (negative, not finite, a delay above a day) is read as empty and written again; it never stops a collector.
A missing `.json` file is empty.
One that cannot be read at all (a symbolic link in its place, a disk error) is not read as empty, so a full cap is never forgotten: the entry's files count as unusable (below).

**Deleting the files is safe between runs**, never while a run or pass is in progress (`./scripts/doctor`).
What is then forgotten: each entry's last request time (the next request does not wait for one), the cap's count (the next pass has a full cap), and the recorded role, until the next scheduled job writes it again.
Never delete a lock file to get a request through: a lock held by a live process is that process's turn.

**When the files cannot be used** (a directory that cannot be created or written, as in a sandboxed agent session or a read-only home; a state file that cannot be read), the door decides once per process and entry, at the first use or the first failure: an entry with a cap (Amazon) is refused by name (`web_door_state_unavailable`), because its cap cannot be counted; an entry without a cap is paced inside the process only.
The weekly run's workflow log and run health name those entries (below).

## The machine's role

Entries marked `run_server_only` in the Host Policy (Amazon and the three PW hosts) are read only on the run server.
On any other machine the door refuses their requests before any pause or connection (`run_server_only`); the refusal names the entry and says that, if the machine is the run server, `AUTOSCOUT_MACHINE_ROLE=run-server` is to be set for the command.
The development machine shares the run server's public address, so a probe from it would spend the server's Amazon allowance or a PW device session.
Since #1394 the PW issue fetch goes through the door, so off the run server it sends nothing and fails by name as `pw_not_run_server`, which is not PW refusing the subscriber link.

The role is found in this order:

1. `AUTOSCOUT_MACHINE_ROLE`: `run-server` or `development`. Any other value is refused for run-server-only entries, with a message that names the two allowed values.
2. The file `machine-role` in the Web Door directory, holding `run-server` or `development`. Any other content counts as no file.
3. A scheduled job: the installed wrapper `autoscout-scheduled-run` sets `AUTOSCOUT_REPORT_RECORD` for every job on the run server (the search, the second attempt, the Kirkus pass, the Amazon list pass). Such a process counts as the run server.
4. Otherwise: development.

A scheduled job whose role is the run server (by step 1 or step 3) writes `machine-role` when it is missing, at its first request to any Host Policy entry (so the nightly Kirkus pass writes it), and later hand-started commands on the server are recognised too.
It never overwrites a file that names a role: to mark a machine as development for good, write `development` into the file.
The wrapper now exports `AUTOSCOUT_MACHINE_ROLE=run-server`; a wrapper installed before #1391 needs no reinstall.

If this machine is the run server and no scheduled job has recorded the role yet, set the role for the command:

```bash
AUTOSCOUT_MACHINE_ROLE=run-server ./scripts/collect-amazon-lists
```

Never use it on the development machine to reach Amazon or PW.

## What the weekly run logs, and what run health reports

Just before its health check, the weekly run logs one `web-door` entry in `workflow-log.json`.
It holds, per Host Policy entry the run's process sent a request to, or found the files of unusable:

| Field | What it holds |
|---|---|
| `requests` | Every request the process sent to the entry, redirect hops included (what the cap counts). |
| `smallest_gap_in_process_seconds` | The smallest time from the end of one of the process's requests to the first connection of its next one. Measured on the run's monotonic clock, the one the pause is kept on. It includes the gap from a redirect answer's end to its hop's start (#1421), so a hop sent without its pause shows here. |
| `smallest_gap_after_another_process_seconds` | The same, when the last request to the entry was another process's (a hand-started pass, say). Measured from that request's recorded end on the wall clock, the only clock processes share. |
| `smallest_gap_seconds` | The smaller of the two. `null` when fewer than two requests are known. |
| `min_delay_seconds` | The table's delay for the entry, for comparison, rounded as the gaps are. |
| `has_cap` | Whether the entry has a cap. |
| `unusable_files` | `null`, or the error's short name when the entry's files could not be used (`EACCES`, `EROFS`, `ENOTDIR`; `unknown` without one). Never a path. |

Gaps and the delay are rounded down to the millisecond the same way, and compared so: a gap at or above the delay never reads as below it, and a shortfall within the delay's own millisecond is not named.
The entry holds entry ids, numbers and codes only: no URL, host name or path.
An entry id must not contain a word the log's sanitizer filters (`token`, `secret`, `password`, `credential`, `api_key`), or its counts vanish from the log; the gate checks every id in the table.

Only the run's own process is counted.
The scheduled Kirkus pass and Amazon list pass run as processes of their own before the run, so their requests are not in the run's log.
A hand-started command is not in it either.

`run-health` reads the entry of the run's latest attempt and prints:

- `web_door_requests=<entry>|<requests>|<smallest gap or none>|<table delay>` for each entry;
- `web_door_gap_below_delay=<entry>|<gap>|<table delay>|in_process` when a gap within the process is below the table's delay;
- `web_door_gap_below_delay=<entry>|<gap>|<table delay>|after_another_process` when a gap after another process's request is more than 0.1 seconds below it. The wall clock can be slewed by NTP while the pause is kept, by at most 45 ms over Amazon's 90 seconds; the 0.1 seconds cover that;
- `web_door_files_unusable=<entry>|<code>|refused` for an entry with a cap, whose requests were refused, or `…|paced_in_process` for one without;
- `web_door_entry_unreadable=<entry>` for an entry it cannot read, `web_door_entry_unreadable=(unnamed)` for one whose name is not a Host Policy id, and `web_door_counts=unreadable` or `web_door_counts=not_recorded` when the whole entry cannot be used.

A step of the wall clock larger than the 0.1 seconds during a pause after another process's request is reported as a gap below the delay, though the pause was kept.

These lines are for the developer.
They never change run health's exit code or the run's outcome, and they never reach the editor's summary or the doctor.
A log from before #1391 has no `web-door` entry, and run health prints none of these lines.

What is checked has three limits:

- The Kirkus pass and the Amazon list pass run as processes of their own and log no counts.
- A run that stops before its health check logs none.
- The lines are printed by the `run-health` command only. Nobody sees a finding without running it.

## Night Replay

A Night Replay sends nothing and skips all of this: it reads and writes no file here, checks and records no role, counts no request and logs no `web-door` entry.

---
status: accepted
---

# One Web Door and a Host Policy table

Issues: #1386 (the plan), #1387 (the stake), #1388 (the table and the door).

## Context

A web host's terms for AutoScout lived in many places: a delay in a source config, a constant beside one fetcher, a rule in an operator document, a sentence in an ADR.
Thirteen modules opened their own connections for page fetches and catalogue lookups, and each kept its own pause, or none.
Two collectors could reach one host seconds apart, a host that refuses automated readers could be requested by a module that did not know it, and the Developer's Amazon rule (requests 60 to 90 seconds apart across all Amazon sites and threads, at most four a pass) was kept by one pass only.

## Decision

**Every request AutoScout's own code sends to a web host goes through the Web Door** (`autoscout/web_door.py`).
The door has three entries.
`send` sends one request and returns the response.
`admit` paces and checks a request whose caller opens it itself, from any thread and under its own deadline, through the admission it yields; the request counts as finished when the caller's block ends, after it has read the response.
`lease` holds a host for a page run, with the bounded handoff of the earlier host lease (#1316).
Reading and decoding a response stay with the caller.
The door's one internal seam is its transport, which opens one hop and never follows a redirect; tests replace it.
A caller may hand the transport urllib handlers for its opener, and only instances of exactly `ProxyHandler` (a `ProxyHandler({})` for no proxy) or `HTTPCookieProcessor`; any other handler, a subclass of either or a handler class included, could follow a redirect or rewrite the request past the door's checks, and the door refuses it before anything is sent (#1390).

**The Host Policy is the one place a host's terms live** (`configs/host-policy.json`, loaded by `autoscout/host_policy.py`).
An entry covers exact hosts, a domain with its subdomains, or every host with a given DNS label, so all national Amazon sites are one entry.
It states whether AutoScout may read the host (and which paths), the minimum delay between any two requests to it whoever sends them, an optional cap per window, whether only the run server may read it, the last robots reading, and a required basis: the issue, ADR, permission or config note behind it.
The door reads a URL's host the way the connection will: percent-decoded as urllib decodes it, IDNA-encoded as the socket layer encodes it, lower-cased, without port or trailing dot, so `www.npr%2Eorg` is `www.npr.org`.
Before any connection is opened it refuses a scheme other than http or https, a host it cannot read as a plain host name or IP literal, a refused host, a path outside the allowed paths, and a request past the cap.
It waits the larger of the delay the caller declares and the entry's minimum delay, with the caller's own wait, and sends one request to an entry at a time, whoever sends it: two worker threads of one run do not send together.
Every redirect hop is read and checked the same way. A hop is a request: it counts in the entry's cap, and since #1421 a hop into an entry with a pause waits it, the larger of the entry's `min_delay_seconds` and the caller's declared delay, counted from the end of the entry's previous request in the admission (the one that answered with the redirect), with the caller's own wait; so two requests to one entry are never closer than its pause, across its hosts. A hop to a host without an entry, or into an entry whose `min_delay_seconds` is 0, is sent at once whatever the caller declared. The door's checks of the hop and the caller's own hop check come before the wait, so a hop either of them refuses costs no wait; the cap is checked after the wait, since its window can free a slot meanwhile, so a hop the cap refuses is refused after its wait. A hop into a refused host is refused, and so is a hop into another entry than the admitted one, or from an unknown host into an entry, because it would skip that entry's pause and cap.
A hop from a host that is not loopback to a loopback address is refused as well, because AutoScout's own services (the search adapter, a tunnel's local end) listen there and a web page must not be able to point a request at them; a hop from loopback to loopback is followed.
A refusal is a `URLError`, so every existing network-failure handler reports it as that source's failed fetch, by name.

**An unknown host is allowed, with the delay its caller declares.**
Most sources are read a few times a week and have no terms of their own; asking for an entry before any first request would stop source probing.
A host with terms of its own gets an entry, with its basis, before its first request.
Loopback hosts are exempt from the table and from pacing.

**What stays outside the door, and why.**
The door is for page fetches and public catalogue lookups.
The model backends (the Claude API, OpenCode Go, and the model calls still outside the model client), the search adapter's call to its search vendor, the AutoScout mailbox, the morning report's mail, Housedb (Ourhouse's database, through its tunnel), Git, the filtering proxy for the OpenCode CLI, and the Run Tape's recorder are not web hosts read for content: each talks to one service under its own credentials and terms, and each is named in the stake's allowlist with its reason.

**The gate enforces it.**
The stake (`tests/test_web_door_stake.py`) fails when a package module other than the door names a connection opener, imports a third-party HTTP library, or holds the name of a network program, unless the allowlist names it with a reason.
A config test checks every committed source config against the table.
Stage 0 stops a weekly run whose Host Policy file is missing or does not validate (`host_policy_invalid`).
The gate cannot see a model's own hosted web search, which reads pages from the provider's servers, nor an agent's own shell, such as Codex during night source scouting; the door promises only the requests the Python process sends.

## Consequences

Callers moved into the door slice by slice (#1386, Migration order), each keeping its own pacing until it moved.
In the first slice the door paced within one process. Since #1391 it keeps each entry's pause, its one-request-at-a-time rule, its lease and its cap across the processes of one machine, through one small state file and two `flock` locks per entry in a machine-local directory outside the checkout; unknown hosts stay paced in process. The run-server-only flag takes effect: such an entry is refused on any machine that is not the run server (`docs/operator/web-door.md`). Two machines are not paced against each other; the run-server-only flag keeps the hosts that count the shared public address off the development machine. Each weekly run logs, per entry, its requests and the smallest gap between two of them, and run health names a gap below the table's delay and an entry whose files were unusable.
Since #1392 the enrichment transport sends through the door, so description enrichment, description adjudication, ISBN completion, work age, original-edition completion with the library catalogues, and the bookseller portal are behind it; the BNE and portal delays are read from the table, and their ledger ceilings stay in the portal ledger.
Since #1393 the capture's shared page fetch, the remaining collectors and the source probe send through the door; the collectors' package no longer exposes `urlopen`, and tests replace the door's one-hop transport instead. Amazon Charts is now paced and capped by the `amazon` entry, its capture allowance scaled by one Amazon delay. The agent-extraction model call stays outside the door.
Since #1394 the Russian-edition lookups, the DNB author lookup and the PW issue fetch send through the door, so every page fetch and catalogue lookup is behind it: the stake has no group of modules not yet through the door, and allowlists only traffic that stays outside for a stated reason. A caller whose redirect chain crosses Host Policy entries, which the door refuses inside one admission, follows the chain itself, one admission per hop: it builds each hop with the door's public `web_door.next_hop`, checks it by its own rule first, and the door then applies the hop's entry. The PW client does so, its own rule being its check of hosts and paths.
Since #1395 the capture hosts that took several requests with no pause have an entry each: Perlentaucher, Nonfiction.fr, Cúspide and Yes24, with their robots readings of 2026-12-09, and BookInfo (retired, its robots file not yet read). None of the four robots files read asks for a delay, so each entry keeps AutoScout's default of 1 second, and each source's capture allowance and the capture stage's budget grow by one entry delay per request after the source's first, as Amazon Charts' did; Nonfiction.fr's also grows by a request's 10 seconds for each review page, which it had not paid for, and BookInfo's for its three requests. The pause runs from when the caller has read the response's body and closed it, and a pause the allowance can no longer pay is retried by the capture's retry pass as a source out of its allowance is (Amazon, with its cap, excepted).
Since #1396 an agent's own `curl`, `wget` or similar to a host in the Host Policy is stopped by a project hook that resolves the host with the same loader, and pointed at `./scripts/read-page`, which reads one page through the door; the hook is a guard for a well-meaning agent, not a security boundary (`docs/operator/web-door.md`).
The table starts from the numbers the code uses today, the smaller one where two callers disagree, so no caller is slowed when it moves.

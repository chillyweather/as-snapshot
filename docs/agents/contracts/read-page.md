# Read one web page

An agent reads a web page through the Web Door, never with its own `curl`, `wget` or another network program (#1396):

```
./scripts/read-page <url> [--out <file>] [--timeout <s>] [--max-bytes <n>] [--max-wait <s>]
```

It sends one GET through the Web Door (`autoscout/web_door.py`), so the Host Policy (`configs/host-policy.json`) applies as it does for every collector: a refused host or path is refused before any connection, an entry's pause and cap are kept across processes (two reads in a row wait the pause), and an entry read only by the run server (Amazon, PW) is refused on any other machine.
A host without an entry is read after a pause of 1 second, the description enrichment's pause between two requests to one host, so two reads in a row reach it at least a second apart.
Redirects are followed as the door follows them, each hop checked; a hop into another Host Policy entry is refused.
It sends the collector's own user agent, never a browser's.

It is not a crawler: one URL per call, no retry.
It is read-only: it writes no state, no ledger and no Candidate History, only the `--out` file when one is given.
An existing `--out` file is replaced, as `curl -o` replaces it, but only by an answer: after a refusal, an HTTP error, no answer or a cut-off body it is kept, and no new file is made; an `--out` that is a directory, or whose directory does not exist or cannot be written, is a usage error before anything is sent.
The Web Door's own files keep the entry's pause and cap, as for any request.

## Which command

| To | Run |
|---|---|
| Show or read one page | `./scripts/read-page <url>` |
| Judge a candidate source (evidence, ledger, feasibility draft) | `./scripts/probe-source --url <url>` (`source-probe.md`) |

A host without a Host Policy entry: read its `/robots.txt` with this command first, and keep to it.
A host or path the door refuses is never fetched another way: not with `curl`, `wget`, a browser tool, a script or another machine.

## Output and exit codes

The body goes to stdout, or to `--out`. One JSON line on stderr reports what happened, printed before the body, so a reader that closes stdout early (`| head`) or a closed stdout (`>&-`) still gets it and the command ends without a traceback:

- an answer: `status`, `final_url`, `content_type`, `bytes`, `truncated` (the body is cut at `--max-bytes`, 2,000,000 by default), and `out` with `--out`;
- an HTTP error: `status`, `final_url`, `error`; no body;
- a refusal: `refused` (the door's reason code), `entry` (the Host Policy entry, or `null`), `message` (with the entry's basis) and `next`, one line saying what to do instead; a redirect into another entry also names that host in `redirect_host` (the door keeps the hop's host, not its URL);
- no answer: `final_url`, `error`.

| Exit | Meaning |
|---|---|
| 0 | answered (2xx) |
| 1 | the host answered with an HTTP error (a redirect past the door's hop limit included) |
| 2 | usage error, before anything is sent (`--timeout`, `--max-bytes` or `--max-wait` not a finite number in range, an `--out` that cannot be written) |
| 3 | the Web Door refused the request (`host_refused`, `path_not_allowed`, `run_server_only`, `cap_used_up`, `web_door_state_unavailable`, a refused redirect hop, `url_unreadable`: no scheme, a broken host, a space, a control character, or a character outside ASCII, which `next` says to percent-encode; the door is not asked, so the entry's next read does not wait) |
| 4 | no answer: the network failed, the timeout passed, the connection broke off or the answer was cut off while read, the waits would pass `--max-wait` in all (120 seconds by default), the Host Policy cannot be loaded, or the body could not be written (to `--out`, or to stdout on a full device; the report line is kept) |

`--max-wait` bounds the sum of every wait of the call: the command's own 1-second pause before a host without an entry, the entry's pause before the request and before each redirect hop, and a wait for another process holding the entry.
A wait that would pass it sends nothing more, and `error` names which wait it was.

After a refusal, follow `next`: a host that refuses AutoScout is never fetched another way, and an entry for the run server is read on the run server.

## The hook

A project hook stops a shell command that would reach a Host Policy host with a network program, and names this command; see `docs/operator/web-door.md`.

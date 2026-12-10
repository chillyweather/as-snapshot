# Source Candidate probe

When the editor explicitly asks to probe proposed or unconfigured sources, the agent MUST use the blessed launcher:

```
./scripts/probe-source
```

In Codex, the single tool-level sandbox-permission request is attached to the full `./scripts/probe-source` invocation, with this exact Russian operator rationale:

«Для проверки доступности предложенных источников нужен сетевой доступ. Разрешить запуск?»

The probe accepts repeatable `--url` values and optional per-candidate `--name`, `--signal-family`, and `--proposing-context` values.
The legacy batch probe returns 0 when any candidate is accepted, 1 when candidates are rejected or malformed without an accepted candidate, 2 for command, input, or storage errors caught by `probe_source_candidates`, and 3 when all candidates defer.
Offline `./scripts/add-source` uses a separate contract: 0 for success, 1 for correctable or other errors including repeated `--url`, 3 when confirmation is required, 4 for retained-evidence defer, and 5 for retained-evidence reject.
A missing proposing context uses the deterministic default `unspecified`; a supplied context is preserved exactly and never inferred from the URL.

Every accepted candidate also gets one deterministic feasibility draft in `data/source-feasibility-drafts` (override with `--feasibility-dir`).
The draft is created only for accepted candidates, never overwrites an existing draft, and contains grounded bounded metadata with an incomplete editorial-rationale section that needs editor or agent judgment.

The probe is read-only with respect to configuration, weekly state, Candidate History, visibility, Editorial Taste Profile, Source Mentions, and Scouting Candidates.
Captures are discarded unless `--keep-captures` is explicit.
A HEAD answered 403, 405 or 501 is followed by the one plain GET, and the GET judges the candidate (#1338); no method is sent twice. Neither request follows a redirect: a HEAD answered 3xx rejects as `head_redirect`, naming its `Location` as scheme, host and path only (no credentials, query or fragment), with no GET sent, and the operator probes that URL instead; a GET answered 3xx, after a HEAD answered 200 or refused, rejects as `get_redirect`, naming its target the same way. The probe's requests that follow no redirect go through the Web Door (#1389): a declared page run's and the Kirkus pass's are admitted by it, the others sent through it, so a host in the Host Policy keeps its entry's minimum delay. A request the door refuses rejects the candidate as `web_door_refused`, naming the door's reason code and entry (`kirkus_web_door_refused` for a Kirkus candidate, `list_page_web_door_refused` for a later page of a run).
A candidate refused with HTTP 401, 403 or 429 carries `client_refusal` in the JSON report: `client_tls` (the client's Python and OpenSSL), `refused_on_first_request`, and a `hint` when the first request was refused (#1247). It is a run diagnostic and never enters the ledger.
A refused HEAD whose GET answered 200 carries no `client_refusal`; when that GET answered otherwise, the hint names the refused HEAD and what the GET returned, not the TLS stack.
Ledger writes use the documented `data/source-candidate-ledger.json` default or the explicit `--ledger` path, both outside weekly state.
Without `--re-probe`, an existing ledger entry returns `already_evaluated` without network access or JSON rewriting.
Pass `--re-probe` explicitly for one fresh bounded HEAD/GET probe of a durable entry; repeated URLs in one batch are still fetched at most once.
The complete history and structural-diagnostic privacy contract is defined in `docs/source-onboarding-runbook.md`.

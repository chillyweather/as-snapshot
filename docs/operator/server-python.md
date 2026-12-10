# The server's Python and its `.venv` (#1247)

The production checkout's `.venv` is built on the project's own Python, never on the operating system's.
`.python-version` at the repository root names the version (`3.12`), and `./scripts/setup-venv` builds the `.venv` from a uv-managed CPython of that version, which bundles a current OpenSSL.

## Why

Ubuntu 24.04's system Python (3.12.3) is linked to OpenSSL 3.0.13 for the life of the release.
From 21 November 2026 the Shopify edge in front of Verso — Forthcoming refused that client with HTTP 429 (`local_rate_limited`) on the first request of each night, and on the retry 60 seconds later.
The same request from the same IP, with the same `AutoScout/1.0` user agent, got 200 from Python linked to OpenSSL 3.5 (uv's 3.12.13 ships 3.5.5).
The edge judges the client's TLS fingerprint, not the request volume.
By 2 December 2026 that no longer held: Python linked to OpenSSL 3.5 and 3.6 both got 429 with the `AutoScout/1.0` user agent, and 200 with Python's default one, from the same IP.
The edge then refused the AutoScout user agent itself, whatever the TLS stack.
Verso — Forthcoming was retired in #1290.
The collector keeps identifying itself as AutoScout: nothing disguises it.

## Building or rebuilding the `.venv`

Between two nightly runs, never while one is in progress (`./scripts/doctor`), in the production checkout.
`./scripts/setup-venv` refuses while the weekly-run guard is held or `autoscout-run.service`, `autoscout-run-retry.service`, `autoscout-kirkus.service` or `autoscout-amazon-lists.service` is active, and when it cannot read the guard (then `./scripts/doctor` shows why).

1. `uv --version`. Without uv, install it for the service user: `curl -LsSf https://astral.sh/uv/install.sh | sh`.
2. `./scripts/setup-venv --dry-run` prints the plan and changes nothing.
3. `./scripts/check-sources > ~/check-sources-before.txt`, still on the old `.venv`. It prints one verdict line per source: `codex-captured`, `precollected`, `inactive`, `skipped`, `ignored` or `failed`. Keep the file outside the checkout; step 6 compares against it.
4. `./scripts/setup-venv`. It installs the Python (`uv python install`), builds the new `.venv` with `uv venv --managed-python` (a system Python is refused) and installs the project into it with pip. The extras are those the code gate keeps on this machine (#1130): `dev`, every extra with a package in the old `.venv`, and those in `data/code-gate/extras.json`; on the server that is `dev,pw`. Name them to override: `./scripts/setup-venv dev,pw`. It ends by printing the new Python and OpenSSL versions and the next step.
5. `./scripts/code-gate --run`, so the checked-out code has passed `./scripts/check` on the new interpreter before the night.
6. `./scripts/check-sources`, and compare its lines with `~/check-sources-before.txt`. No source should be `failed` that was not `failed` there. A refused source's line names the client's Python and OpenSSL, which should be the new ones. Verso — Forthcoming is retired (#1290), so its line reads `inactive` and it is not fetched.

While it builds, the old `.venv` is held as `.venv.setup-old`. When any step fails, the new one is removed and the old one moved back, so a failed build changes nothing. When it passes, the old one is kept as `.venv.previous`, replacing an older `.venv.previous`.
A `.venv.setup-old` left by an interrupted run stops the next one until it is moved back or deleted.

## Rolling back

```bash
mv .venv .venv.failed && mv .venv.previous .venv
```

then `./scripts/code-gate --run`. Do it between nightly runs.
The new `.venv` links to its uv-managed Python under `~/.local/share/uv/python/`; removing that Python breaks the `.venv`, so rebuild with `./scripts/setup-venv` after any `uv python uninstall`.

## What the run reports

- Stage 0 (`toolchain-preflight`) records the Python and OpenSSL versions under `tls_client` in the run log. Below OpenSSL 3.5 it is `degraded` with `tls_client_openssl_below_floor`. It is a developer diagnostic: it never stops the night and never changes the stage's status or the editor's output.
- A live fetch refused with HTTP 401, 403 or 429, or by a bot-protection challenge, carries `client_tls` (Python and OpenSSL versions) in its `debug_metadata`, and, for a configured page source, `refused_on_first_request`: whether the refusal came before any request to the source got through in that collection. Every collector error of a configured page source's fetch also carries `source_reached`: whether any request to the source got through before it. On a retried source the run's marker is true only when the retry was refused on its first request and the first attempt's `source_reached` is false; a retry that failed without a refusal carries no marker, whatever the first attempt said. Each attempt in `capture_attempts` keeps its own marker. `./scripts/check-sources` prints the client stack on a refused source's line, and `./scripts/probe-source` adds `client_refusal` to the candidate's report.
- A refusal on the first request points at the client fingerprint; one after earlier successes points at request volume.
- The editor's note stays «сайт не пускает сборщик».

# Model qualification

## Blessed model qualification (Issue #734)

The extraction model is pinned in `configs/codex-model-pin.json` (Issue #731); since 2026-11-26 it is `deepseek-v4.1-flash` at effort `high` on `opencode-go` (#1065), as is the description pin, and since 2026-11-27 adjudication is `deepseek-v4.1-flash` at `high` on `opencode-cli` through the `adjudication` entry.
When the operator asks to evaluate a new model for extraction, or Stage 0 reports `codex_pinned_model_unavailable`, use:

```
./scripts/qualify-model --model <name> [--effort medium]
```

It replays the frozen benchmark on the backend `--backend` names (the Codex CLI by default), several times per source, and writes a PASS/FAIL report under `data/model-qualification/reports/`.
`--backend claude-api` runs the candidate on the Claude API instead (#1149), with the key in `~/.config/autoscout/claude.env`; a source the backend refuses because it mentions `publishersweekly.com` is excluded, not scored, and named in the report under "Excluded sources".
`--backend opencode-go` runs it on OpenCode Go (#1065), with the key in `~/.config/autoscout/opencode.env`; it excludes no source for PW text. Before any benchmark call the candidate is checked against the OpenCode Go model catalog, by the rule Stage 0 uses: a model the catalog does not list, an effort it does not list for the model, or a model it marks as training on requests (`go.training` true) is an input error (exit 2) naming the candidate and, for the effort, the efforts the catalog lists. A catalog that cannot be read, or an entry without the effort list or without the training flag, is an input error too: a qualification report is pin evidence and is never produced unverified. A pinned baseline that runs on `opencode-go` is checked the same way. On exit 2, report the message to the operator and do not retry with another effort or model unasked.
It compares the candidate with the report the pin cites while that report is for the pinned model, effort and backend and covers the current benchmark, recall rule, sources and repetitions, and runs the pinned model again only when it does not or on `--rerun-baseline`.
It does not fetch source pages, call Git, or touch weekly or editorial state, and it never changes the pin.
Changing the pin is a separate reviewed commit that cites a PASS report in `qualification_report`.
`./scripts/qualify-model --refresh-benchmark` rebuilds the benchmark from committed weekly runs, and runs only on explicit operator request.

## Blessed description model qualification (Issue #843)

Grounded description synthesis runs on the `description` pin. On 2026-11-26 Dima moved it to `deepseek-v4.1-flash` at effort `high` on `opencode-go` ahead of the blind review of the qualification of 2026-11-25 (verdict `pending_blind_review`), because the Codex account was exhausted; the blind review is still owed and can reverse the pin.
When the operator asks to compare models for description synthesis, use:

```
./scripts/qualify-description-model --candidate <model>:<effort> [--candidate ...]
```

It replays the frozen synthesis benchmark through Codex and writes a comparison report and a blind-review sheet under `data/description-qualification/reports/`.
A candidate written `claude-api/<model>:<effort>` runs on the Claude API (#1149); items it refuses because their evidence mentions `publishersweekly.com` are excluded, not scored, and named under "Excluded items".
A candidate written `opencode-go/<model>:<effort>`, such as `opencode-go/deepseek-v4.1-flash:high`, runs on OpenCode Go (#1065) and excludes no item for PW text. Each such candidate is checked against the OpenCode Go model catalog before any benchmark call, by the same rule as `--backend opencode-go` above.
It does not fetch source pages, call Git, or touch weekly or editorial state, and it never changes a pin.
`--score <report-dir>` folds the human blind-review ratings into that report; `--refresh-benchmark` rebuilds the benchmark from Git history, and runs only on explicit operator request.
The procedure, metrics, and pass criteria are in `docs/description-model-qualification.md`.

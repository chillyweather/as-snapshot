# PM deal-email pre-collection (Issue #946)

Publishers Marketplace deals reach AutoScout as the member's "Today's Deals" emails in a dedicated mailbox, read by their own pass.
`./scripts/run-weekly` starts that pass itself before the source check, on every weekly run, so a weekly run needs no separate PM step.
The pass opens the PM mail folder read-only, may spend at most 5 minutes, and reports through the shared heartbeat as `Сбор PM: прочитано писем N.`, at most once per 60 seconds and with no titles.
During the pass, `./scripts/doctor` reports it as `run-in-progress` with its counts, elapsed time against its budget and the last snapshot time, with no escalation question.
When idle, `./scripts/doctor` also reports the last PM pass: its status, date and counts, the size of the last result, and the emails awaiting a retry.
No outcome of the pass stops the run: a failed or cut-short pass is reported for PM alone, by name.
Deals emails that parse into no deal at all are a named failure (`pm_no_deals_parsed`), not an empty success; a week with emails but no new deal, or with no new email, is reported as collected.
A deals email the pass cannot read is kept in the watermark's `awaiting_retry` list and read again on every later pass until it parses or the header search no longer returns it (#1227); new emails are read before the retries.
A failed fetch of a retry ends the pass `partial` (`pm_retry_fetch_failed`) with the new emails it read kept; any entry that leaves the list unread counts as given up.
Only new emails decide `pm_no_deals_parsed`: at least one new email read and no new email with a deal; retries neither raise nor suppress it.
While emails await a retry or were given up, the weekly completion names PM as incomplete coverage by category; the counts are in the pass summary in the run log, and `./scripts/doctor` shows the number awaiting a retry in its last-pass line.
Only one PM pass runs at a time: a second pass refuses with `pm_pass_in_progress` and writes nothing.
When the operator or the editor asks to collect or refresh PM deals outside a weekly run, use:

```
./scripts/collect-pm-deals
```

It reads the mailbox over the network, so in Codex the single tool-level sandbox-permission request is attached to the full `./scripts/collect-pm-deals` invocation, with this Russian rationale:

«Для обновления данных Publishers Marketplace нужен сетевой доступ. Разрешить запуск?»

It writes only under the Git-ignored `data/pm-precollection/` and prints counts with no titles.
It never prints or stores the mailbox address or password; they come from the environment or the operator's key file outside the repository.

The deal logline leaves the Git-ignored pass result only for the PM logline descriptions of the weekly run (#950): to the model the description pin names, and, when that call was a Codex call that failed and `pm_logline_deepseek_fallback` is on, to the DeepSeek API.
The operator confirmed on 2026-11-12 that PM deal text may be sent to DeepSeek when necessary.
The operator confirmed on 2026-11-25 that PM deal loglines may also be sent to the model a stage is pinned to on the OpenCode Go model backend (`opencode-go`, #1065): with the description pin on that backend, as it is since 2026-11-26, the PM logline stage sends each logline there.
The DeepSeek fallback does not start after a call on that backend either: its precondition is a failed Codex call.
The Claude API model backend (#1149) still refuses, before sending anything, any request that carries a deal logline, so with the description pin on that backend the PM logline stage sends no logline anywhere, reports each book as `pm_text_not_permitted`, and does not turn to the DeepSeek fallback, whose precondition is a failed Codex call.
Only the title, the authors and the logline of one deal are sent, and nothing but the logline's digest and the Russian description is kept.
The DeepSeek key comes from the environment or the operator's key file outside the repository and is never printed or stored.
The mailbox setup and the procedure are in `docs/operator/pre-collection.md`.

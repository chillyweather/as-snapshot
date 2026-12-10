# Rights requests that came from AutoScout (#1258)

The measure of whether AutoScout leads to acquisitions is how many rights requests came from the books it showed, and how many of those reach an offer or a contract.
This report counts them over the machine-local cache of [Ourhouse's rights requests](housedb-rights-requests.md) and Candidate History.

## The command

On a request to count the rights requests that came from AutoScout, run:

```
./scripts/autoscout-requests-report
```

It is offline and read-only: it makes no Housedb request, needs no tunnel, calls no model and changes nothing.
An SQLite state database is opened read-only and never migrated.
It reports the last pull, whose date it prints; for current statuses, pull first as the rights-request contract says.
Relay its lines as they are.

`--since YYYY-MM-DD` sets the first day of the period (default `2026-07-01`).
`--state-dir` names the state directory whose Candidates are matched (default `runs/current-weekly-pilot-russian`).
`--json` prints `{"since", "pulled_on", "editor_foreign_requests", "marked", "inferred"}`, where `marked` and `inferred` each hold `total`, `by_status` (`status`, `count`; most frequent first) and `advanced` (`title`, `status`).

| Exit | Meaning |
|---|---|
| 0 | The report was printed. |
| 2 | The cache is missing or unreadable (run `./scripts/collect-housedb-requests`) or is kept where it could be committed or published (see the rights-request contract), or Candidate History cannot be read or holds no book. One Russian line says which, with `--json` too. An unusable `--since` also exits 2. |

## What is counted

Every count is over the cached requests that are not deleted, were created on or after `--since`, and are foreign: `OriginalLanguageId` is not `RU`, a missing language counting as foreign.

- **The editor's total** is the foreign requests whose `ManagerId` is one of the token owner's employee ids.
- **Marked:** the note contains "autoscout", "auto scout", «автоскаут» or «авто скаут», in any letter case, whoever filed it and whether or not it matches a Candidate. So marked requests of other employees are not part of the editor's total.
- **Inferred:** an unmarked request of the editor that some Candidate accepts by the matching of the rights-request contract, created on or after the day that Candidate was first seen. For a book added by an archive backfill, first seen means the day the backfill was applied, not the older archive issue date the record carries. Each request counts once.

Marked requests are exact.
Inferred requests are an estimate: the editor may have met the book elsewhere, and a request under a title AutoScout does not know is missed.
A Candidate that AutoScout already had, later merged with its copy from an archive backfill, counts from the day the backfill was applied, because the merged record no longer holds the earlier day.
A request filed between the two days is then not counted.

The offers and contracts listed are the requests whose current status id is 8 («Предложение отправлено»), 9 («Предложение принято») or 12 («Контракт подписан»).
A request that passed one of these and moved to another status is not listed: the cache holds only the current status, and statuses are entered unevenly.

## Privacy

Of a request, only its original title, its status and counts may appear.
Nothing from `Note`, `AmazonLink` or `ShortDescription` is ever printed, and the cache itself is never printed or quoted.

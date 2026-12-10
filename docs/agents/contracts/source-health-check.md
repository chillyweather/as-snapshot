# Blessed source health check

When the editor asks whether the sources are working
(e.g. «Проверь источники», «Источники в порядке?», "check the
sources"), the agent MUST use the blessed launcher:

```
./scripts/check-sources
```

Like the weekly launcher, it resolves the project interpreter
automatically; the agent must NOT expose raw `python` invocations. The
probe fetches source pages live, so in Codex the single tool-level
sandbox-permission request is attached to the full
`./scripts/check-sources` invocation, with a concise Russian rationale:

«Для проверки доступности источников нужен сетевой доступ. Разрешить
запуск?»

The check is read-only diagnostics: it never modifies weekly state,
candidate history, configuration, or Git, and it does not trigger the
weekly workflow, auto-completion, or the editor-feedback protocol. The
agent relays the result as a one-line Russian summary («Все N
источников доступны» or «Недоступны: <names>») followed by the
technical verdict table for reference. A failed source here is a
source-health finding to report, not something to silently repair.

A refused source's line (HTTP 401, 403, 429 or a bot-protection
challenge) also names the client's Python and OpenSSL, and says when the
refusal came on the first request (#1247). That part is developer-facing:
the Russian summary does not change, and a refused source stays «сайт не
пускает сборщик» for the editor.

On a machine that is not the run server the two Amazon Charts sources
are reported as `skipped` («not checked here: this source is checked only
on the run server»): they are not counted among the unavailable sources,
and the agent tells the editor «Amazon Charts проверяются только на
сервере во время ночного поиска; это не проблема источника». On the run
server the check spends the Amazon entry's whole cap of 4 requests and
takes about four and a half minutes for the two sources; a source
`skipped` there because the host's request cap is used up is reported as
«Amazon сейчас не проверить: лимит запросов исчерпан, ночной поиск проверит
источник сам». A check shortly before the 00:40 Amazon list pass or the
night's capture can make those report `cap_used_up`. When Amazon refuses
one Amazon Charts source, the other is not requested and is reported as
`skipped` («not checked: the host refused another source in this check»):
only the refused source counts as unavailable, and the agent tells the
editor «Amazon отказал первому источнику, второй не запрашивали; ночной
поиск проверит его сам».

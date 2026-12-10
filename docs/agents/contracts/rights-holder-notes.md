# The editor's notes on rights holders (#1259)

Read this file in full before the first `./scripts/rights-holder-notes` call for a request.
The two-phase protocol of `AGENTS.md` ("Mandatory editor-feedback protocol") applies to every `add` and `remove`.

## When to use it

The editor tells the agent a fact about a rights holder that Housedb does not record, for example «С этим издательством мы не работаем» or «Немецкий Penguin с нами работает».
Kind `cannot`: Ourhouse cannot work with this holder.
Kind `works`: this division or route works.
The editor asks to remove such a note («Убери заметку про Йель»).
A remark that does not state such a fact authorises nothing: ask exactly one concise Russian clarification.

## What a note is

A note holds the holder group, the kind, the editor's wording verbatim and the date.
From the next render it is shown on the card of every book whose publisher belongs to that group, in the line «Правообладатель и [издательство]», as «Заметка редактора от <date>: <text>» after the group's track record, in the order the notes were added.
A note is never a filter: it never hides a book, never changes the order, the tabs, the visibility or a score, and it is not an Editorial Taste Profile entry.
A taste or a wish to hide books is Level 1 feedback of its own (`docs/agents/contracts/editor-feedback.md`), not a note.

## Where the notes live

`rights-holder-notes.json` in the state directory (`runs/current-weekly-pilot-russian`), committed with the rest of the weekly state.
Until that file exists, the notes in effect are those seeded in the rules file `configs/rights-holder-groups.json` (#1257).
The first confirmed `add` or `remove` writes the file from the seeded notes with the change applied (`seed_will_be_moved: true` in the preview); from then on the file alone is in effect, and the rules file's `notes` are ignored.
Never edit `rights-holder-notes.json` by hand, and never edit the rules file's `notes` to change a note.

## The commands

`./scripts/rights-holder-notes list` prints the notes in effect, with their ids, and says whether they come from the state file (`source=state`) or are still the seed (`source=seed`); `--json` prints one object `{"source", "notes"}`.
It is read-only.

`./scripts/rights-holder-notes add --group <name> --kind cannot|works --text "<the editor's words>" [--date YYYY-MM-DD]`
`./scripts/rights-holder-notes remove --id <id from list>`

`--group` is a group's name, or a publisher or imprint that names exactly one group ("Goldmann" is the German Penguin Random House group); the note is stored under the group's own name.
A text that names several groups is refused with the groups listed: ask the editor which one.
A text that names no group is refused.
Only when the editor names a holder that is no group, add `--new-group`: the name is stored as written and the note shows on the books whose publisher names it as whole words.
A name that names an existing group, by its name or by a publisher or imprint of it, cannot be a new group: `--new-group` refuses it and lists the groups it names.
That holds for the groups the editor created earlier too: after a note under `Arcadia`, `Arcadia Press` cannot be a new group, since it would hide the earlier note on such books; the same new name in another case reuses the first spelling.
If the editor means a holder that the rules file wrongly attributes to an existing group, that is a correction of the rules file, a Level 2 technical request, not a note under a new name.

`--text` is the editor's wording verbatim on one line, at most 1,000 characters: surrounding whitespace, line breaks included, is dropped; nothing else is changed, and a line break that remains inside is refused.
Never translate, summarise or normalise it.
`--date` defaults to today in a preview; a confirmed `add` must name it (exit 2 otherwise).
A note identical to one in effect (same group, kind and text) is refused, naming the existing id.

## The two phases

1. Run the command without `--confirmed-by-editor`.
   It prints the preview (`note` as it would be stored, `group_is_new`, `seed_will_be_moved`, `confirmation_required: true`) and exits 3, changing nothing.
2. Ask exactly one concise Russian confirmation question that quotes the editor's wording and names the holder group as the preview shows it (and says when it is a new name).
3. Only after the editor confirms, run the command again with `--group` set to the group name the preview showed in `note.group` (with `--new-group` for a new name), `--date` set to the date it showed in `note.date`, the same `--kind` and `--text`, and `--confirmed-by-editor` added.
   An exact group name always resolves to that group first, and a fixed date keeps a confirmation after midnight from storing another note than the one previewed.
   For `remove`, add only `--confirmed-by-editor`.
   Never pass the flag before the editor confirms.
4. Render the review (`render-review`) and persist the state, as after other confirmed editor changes.
5. Give the concise Russian summary under the exact heading `Что AutoScout узнал`: the editor's wording verbatim, what was recorded (the group and the kind, or the note removed), and that it shows on the cards of that holder's books from this render.

## Exit codes

- `0`: listed, or the confirmed change is written.
- `3`: a preview; nothing changed.
- `1`: `remove` of an id that is not in effect (`{"status": "not_found"}`); run `list`.
- `2`: an input error (`{"status": "input_error", "error": ...}`): a bad kind, text or date, a confirmed `add` without `--date`, a group refused as above, a missing state directory, an unusable rules file, or an unusable `rights-holder-notes.json`.
  An unusable notes file is never overwritten: tell the editor in Russian that the notes file is damaged and escalate (Level 3); do not repair it by hand.
- `6`: `reason_code=weekly_run_in_progress`.
  Tell the editor in Russian «Изменение не сохранено, потому что идёт еженедельный поиск», do not retry in a loop or remove the lock, and repeat the same confirmed command after the run finishes.
  Previews and `list` are never blocked.

## A damaged notes file

The file is unusable when it is not UTF-8 JSON of the shape above, repeats a key in any object, or holds a note the commands would refuse.
While `rights-holder-notes.json` is unusable, the cards show the track records without any editor's note, never the seeded notes in its place, and the render prints `warning=rights_holder_notes_invalid`.
The weekly completion names it as «[внутренняя база]: правообладатели (файл заметок редактора о правообладателях повреждён, заметки не показаны)».

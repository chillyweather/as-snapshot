# A ranking row may declare its contributor roles and title suffixes

Issue: #1277.

## Context

Some lists print contributor roles inside the author field.
The Yes24 history list prints `황현필 저` and `유발 하라리 저/ 다니엘 카사나브 그림/ 다비드 반데르묄렝 편/ 김명주 역`; the Kinokuniya shinsho list prints `林 真理子【著】`.
Kept as printed, the role becomes part of the author and the book no longer matches the same book from another source.

Translations cannot be dropped either.
`adult_nonfiction_exclusions` matches titles as substrings, and `역` (translator) also occurs in `역사` (history).

Kinokuniya titles end with the name of the series (`… 幻冬舎新書`), which breaks matching in the same way.

## Decision

A `ranking-table` source may declare how its rows print these values:

- `ranking_author_role_format`: `trailing-word` or `lenticular-bracket`.
- `ranking_author_roles`, `ranking_author_ignored_roles`, `ranking_author_excluded_roles`: whole role words in disjoint lists.
- `ranking_title_suffixes`: texts removed from the end of a title. They may be declared without roles.

They are declarations, never inferences, and no model applies them.
Declaring any of them requires `ranking_row_selector`, with `ranking_author_selector` for roles and `ranking_title_selector` for suffixes, also on a table that declares only `metadata_ranking_table`.
The row parser applies them once, so the fetch plan, the model input, grounding, completeness, the probe and replay fixtures read the same values.
A row keeps the printed title and author beside the clean ones.
Retained catalog author evidence is matched on the clean title.

### Formats

`trailing-word`: groups are split on `/`, names inside a group on `,`, `，` and `、`, and the last whitespace-separated word of the group is its role.
A group without a declared role, without a name, or with an empty name is an error.

`lenticular-bracket`: names are split on `/` and `／` outside brackets, and `【role】` follows its name directly.
A foreign form in `〈…〉` or `＜…＞` is dropped only where it ends a name: directly before `【`, after `】`, before `/`, or at the end of the field.
Anywhere else it is an error of the row, so a clean name is always one run of printed text and the author check finds it in the capture.
A name without its own role takes the next role of the field, and a field that prints no role at all names authors.
A name after the last role, text after a bracket, or two brackets after one name is an error.

A role is matched as a whole word, so `역` never matches `이역`, and a combined role such as `【編著】` is its own word.
The clean author value is the author-role names joined with ` / `.
A row with no author-role name is an error unless the source declares `ranking_author_optional` (ADR 0013).
An empty author field is not read as roles; ADR 0013 and retained catalog evidence decide it as before.

A title suffix is compared after whitespace normalisation, only where whitespace precedes it, longest first, at most once, and never when it would leave an empty title.
`adult_nonfiction_exclusions` still match the title as printed, and a declaring source shows the extractor and grounds only the rows they leave.

### Excluded rows

A row that prints an excluded role is dropped, even when the rest of the field is an error.
It is never fetched, shown to the extractor or grounded.
It still counts as a raw row, so the probe and the detail fetch plan still check its shape (rank, title, and the identifier or detail link), but not its author.
A list whose every row is excluded by role has no eligible row: a weekly run reports it as a failed empty extraction, exactly as a list whose every row is excluded by title.

### Unknown roles

A role in no list is an error of its row.

The probe rejects the page and names the row rank and the role, so the operator completes the lists before onboarding.

A weekly run leaves the row out and names it by title as incomplete coverage, as a skipped detail page is named (ADR 0011, Issue #1163).
It does not fail the source, and it does not need `ranking_accept_incomplete`, because a new role word on one row says nothing about the others.
When errors leave no readable row at all, the page fails closed.

A row a title exclusion drops is out of scope either way, so its contributor field is neither a probe error nor reported.

### Model input

The raw page prints the roles and the excluded rows, so an extractor that read it would return values grounding refuses.
A declaring source therefore gives the extractor compact clean rows on both routes: rank, title, author, the list identifier where there is one, the heading, and the declared reporting-date element.
The same rows replace the list HTML in the file a Codex extraction reads; the retained capture keeps the raw page as evidence.
A page is cleaned once: the page data carries an in-memory stage that later passes respect and that a capture file cannot supply.
A manual extraction reads the derived copy named in the work item's `extractor_input_file`; the copy is not committed, and validation reads the retained capture.
A declaring source must not also declare a `POST` request, `ranking_response_html_field`, `ranking_identity_url_template` or `entry_scope_selector`.
Their captures carry further raw rows or point the extractor at containers the clean rows do not have, so the configuration, scaffold and probe checks refuse the combination by field name.
A `ranking_reporting_date_selector` that uses a class name of the clean rows (`heading`, `ranking-row`, `rank`, `title`, `author`, `identifier`, `detail-link`) is refused too, because the extractor could not tell the date from a row.

### Freshness and fixtures

The undated-freshness fingerprint (ADR 0012) covers the printed title and author of every raw row, so a declaration does not change what a printed field adds to it.
A row without a printed author adds its retained catalog author, as it did before this decision.
That author is matched on the clean title, so a changed `ranking_title_suffixes` can add or remove it and count as row movement.
A replay fixture carries the printed text, including excluded rows, and must parse back to the same clean rows.

## Consequences

Sources without these declarations give identical rows, model input and fingerprints.

A wrong list is visible: an unlisted role is reported, never guessed.
A role declared as ignored or excluded by mistake is not visible, so the lists are part of the onboarding review.

# A bounded annual award list is its own contract family

Issue: #577, amended by #578, #795 and #1279.

## Context

An annual award shortlist page could pass neither contract family.

`exact-book-list` grounds a mention in a book-level title link.
A shortlist page usually has none: `Memorial Days, Geraldine Brooks (Hachette Australia)` is one line of plain text.

`ranking-table` accepts unlinked rows, but describes a recurring ranking.
It requires a reporting period or the undated row-movement declaration of ADR 0012, a rank, an identifier, and title exclusion terms.
An award has no weekly period and no freshness window, its rows are unranked and carry a publisher rather than an ISBN, and its own rules already exclude fiction.
A declared 365-day maximum age, a document-order rank, or filler exclusion terms would each be a declaration that states nothing true about the page.
The undated policy of ADR 0012 is no substitute either: it reports an unchanged list as frozen, and an award shortlist is unchanged by design until the next edition.

Eight previously rejected first-party sources and two open issues, #573 and #574, sat behind this.

## Decision

A bounded annual award list declares `contract_family: "award-list"`.
The family lives in `autoscout/award_list.py` and adds no collector code: the page is fetched and extracted like any other configured page, and the family supplies the declaration, the page check, and the grounding.

`ranking-table` is unchanged.
Not one of its declarations became optional, and `award-list` shares no validator branch with it.
An `award-list` source that declares any `ranking_*` field or `adult_nonfiction_exclusions` is refused, because nothing would read them.
An `expected_sort_label` is refused too: an award category is a set with no sort order, and the replay page keeps only the headings, the year, and the rows.

The source declares five things, and may declare six more.

`award_year` is the edition year.
`award_category_heading` is the exact visible heading above the rows.
`award_row_selector` names the row element: `li`, `p`, `tr`, `dd`, `div`, or a class selector.
`award_row_format` is one row written out with placeholders, for example `{title}, {author} ({ignored})`.
`award_expected_row_count` is the exact number of rows.
`award_year_selector` is optional and names the one element that states the year; without it the year is read from the visible headings outside the award rows.
It names a label, not a container: an element that contains an award row, sits inside one, or holds more than 200 characters is refused, because a row title such as `Life in 2026` would otherwise supply the year.
`award_author_conjunction` is optional and is the word this page puts between the last two author names, such as `and` or `och`.
`award_row_split_first` is optional and states that when a row repeats a separator, the first one divides title and author.
`award_additional_category_headings` is optional and lists the exact headings of further categories of the same award on the same page (#578).
`award_row_title_element` is optional and names the emphasis element each row sets its title in: `em`, `i`, `cite`, `b`, or `strong` (#578).
`award_category_label_element` is optional and names the bold element, `b` or `strong`, a page sets a whole category label paragraph in when it uses no heading element (#795).

A row format is a template rather than a regular expression.
`{title}` and `{author}` appear exactly once, `{rank}` and `{identifier}` are optional, and `{ignored}` stands for text the row carries and the mention does not.
Two placeholders must be separated by literal text.
A template cannot be malformed into a pattern that matches everything, and it reads like the row it describes.

Rank and identifier are optional because the format decides them.
A format without `{rank}` describes an unranked list, and a mention that supplies a rank for it is refused as ungrounded.
A format with `{rank}` lets a mention carry that rank, checked against its row, without requiring it.
The scaffold and the configuration loader both call `validate_declaration`, so they cannot disagree about what is required.

The source cadence must be annual.
The annual source audit is what reports a list one edition behind, and it reads only sources that declare an annual cadence.

## What fails closed

The category is the text between its heading and the next visible heading of the same or a higher level.
The heading must appear exactly once.
A renamed, removed, or repeated heading refuses the page.

A news article often labels its lists with a bold paragraph, `<p><strong>Nominowani w 2026 roku</strong></p>`, and not with a heading element (#795).
A source that declares `award_category_label_element` reads its category headings from such paragraphs instead.
A label is a visible paragraph whose whole visible text is set in exactly one element of the declared kind.
A paragraph with text outside that element, with two such elements, or with a row inside it is prose and bounds nothing.
The category runs from its label to the next label paragraph, whatever that one says, or to the next heading element of any level.
On such a page a heading element with the declared text is not the category, so a page that changes its labels to headings is refused until the declaration is changed.
The declaration cannot be combined with `award_row_selector: p`, because a paragraph cannot be both a row and the label that bounds the rows.

Every row in the category must match the format with a nonblank title and a nonblank author.
One row that does not refuses the page, so a row that loses its title or author is never dropped quietly.
A row that can be divided into title and author in more than one way refuses the page as well.
Every way of dividing the row among the format's fields is tried, so a second reading is found whether the repeated separator sits in the title, the author list, or ignored text.
A row longer than 500 characters is prose rather than a title and author line, and is refused.
`The Long Coast, A Memoir, Mara Ellison (Press)` reads equally as a title with a subtitle or as a title with two authors, and a mention is grounded against whichever reading the parser took, so a wrong reading would ground itself.
A source that declares `award_row_split_first: true` takes responsibility for the first reading; without the declaration the page is refused.
An empty row element is a row that states neither, and refuses the page too.

A source that declares `award_row_title_element` reads the title from the page's own markup instead of from punctuation.
`<em>Always Home, Always Homesick</em>, Hannah Kent (Picador)` has a comma inside its title, and the first separator is the wrong one.
The marked element must begin where the title begins, and end where the title ends or inside the separator that follows it: a page writes `<em>Guts</em>, ` and `<em>Guts, </em>` for the same row.
A row with no such element, with two, with an empty or hidden one, or with one that covers only part of the title or runs into the author refuses the page.
The declaration and `award_row_split_first` are two rules for the same boundary, and a source that declares both is refused.

The row count must equal the declared count.
A shortlist that grows, shrinks, or is replaced by its winner refuses the page until the declaration is changed.
With `award_additional_category_headings`, every declared heading must appear exactly once and every declared category must hold the declared count.
A book listed under two declared categories refuses the page: it is one book and one mention, and two rows would expect two.

Each mention must match one row of the category by exact title.
Its primary authors must be exactly the complete names the row lists.
The author text is split on `,`, `;`, `/`, `&`, and the declared `award_author_conjunction`.
A truncated name, a name split in two, several names joined into one, a wrong name, and a partial list are all refused.
The conjunction is declared rather than derived from the source language, so `y` separates two authors only on a page that declares it and stays inside `José Ortega y Gasset` everywhere else.
The same split gives the author display the probe reports and the helper sidecar is keyed by: the names joined with ` / `, which is how collection joins a mention's authors when it looks the sidecar up.
A name that itself contains a separator, such as `Martin Luther King, Jr.`, cannot be stated by the split: a row whose author list contains a bare name suffix (`Jr.`, `Sr.`, `III`, `PhD`, an honour such as `AM`) refuses the page, because reading it would publish a cut name and a coauthor who does not exist.
A row is matched to the format by a bounded search, not by running the pattern, so a row that almost fits is refused as quickly as one that does not fit at all.
A supplied `isbn` or `current_rank` must be the value its row states; any other nonblank value, including a placeholder such as `N/A`, is refused.
`source_url` and `evidence_url` must both be the configured page.
A supplied `source_week` is refused, because the page states no period.
A mention may carry only the fields a row can ground, plus the helper metadata; a publisher, a publication year, or a description is refused as an unsupported fact.

## The award year

The page must state the declared year, and must not state a newer one.
A page that shows 2027 while the source declares 2026 has rolled over, and its rows are no longer the declared rows.

The declared year is then aged against the reference date of the run or the capture.
A year more than one behind is refused as stale.
A year more than one ahead is refused as unpublished.
A capture with no reference date is refused, because a year that cannot be aged is not known to be current.

A year exactly one behind is collected and reported.
Most nonfiction awards announce late in the year, so a 2026 list in mid-2027 is usually the latest edition, and refusing it would silence a correct source for months.
The annual source audit reads `award_year` and reports such a source as `rollover-check-required` in the run record.

## Consequences

Existing ranking-table sources are unaffected.
PublishNews, Publishers Weekly, and the Audible and Amazon charts keep their declarations and their verdicts.

A page that lists several award categories is one source (#578).
A Configured Source is identified by its URL: the Source Proposal, the Source Candidate Ledger entry, the lifecycle metrics, and the source-run record are all keyed by it.
Two sources on one URL would share one proposal and merge their metrics, so the first decision here, one source per category, could not be carried out.
The source declares its first category in `award_category_heading` and the others in `award_additional_category_headings`.
The categories share the year, the row element, the row format, and the row count.
A category that is not adult nonfiction is left undeclared; it is not filtered by title terms.

The replay fixture retains each declared category heading, the text that states the year, and the row lines with their declared title element.
A declared category label stays a bold paragraph in the fixture.
It does not retain other categories on the same page.

Four shapes were not covered.
A row whose title and author sit in separate elements with no literal text between them cannot be described by a format; since #1279 such a row is read by `award_row_fields`, described below.
A category whose rows are themselves headings ends at its first row.
A row whose title and author boundary is ambiguous, for which the first separator is not the right one, and whose title is not set in one emphasis element cannot be read.
Declared categories of different sizes cannot share one row count.
Each needs its own declaration and is left until a source requires it.

The National Book Critics Circle page is outside this family too (#1205).
It sets every category heading inside a list item and repeats it for the winners, the finalists and the longlist, with one, four and five rows and two kinds of markup, while a source here states one count and one heading that appears once.
Its counts also change at each stage of one edition, so a fixed count would refuse a correct page three times a year.
That source stays on agent extraction and declares `page_category_allowlist`: code keeps an extracted book only when one row under a declared heading of the captured page states its title and author (`autoscout/page_category_allowlist.py`).
The declaration checks which category a book stands in. It does not ground the rest of a mention and does not replace this family where this family fits.

## Amendment: prize phrase, rows container and row fields (#1279)

The Shinsho Taisho page (https://www.chuko.co.jp/all-label/chuokoron/shinsho_award/) is outside the shapes above.
Its year and its headings are images, so no heading or single element states the year.
It has no category heading.
Places 1-3 and 4-20 use different markup, title and author sit in separate elements, and the row also prints the series.
Its ranks are images with ties.

Three optional declarations describe such a page, each replacing declarations that describe the same thing another way.
A source that declares a new one together with one it replaces is refused by `validate_declaration`, so the scaffold, the configuration loader and the probe refuse it alike.

`award_year_phrase` is the prize's name with `{year}` in it once, such as `新書大賞{year}`, and must contain literal text beside `{year}`.
The year is read only from occurrences of that phrase in the page's visible text, after NFKC normalization, so the full-width `新書大賞２０２６` is an occurrence.
A year anywhere else on the page, in a date, a file name or the browser title, states nothing: document metadata is not page text.
The phrase is matched within one run of text.
Inline markup does not end a run, so `新書大賞<time>2026</time>` is an occurrence.
A line break or a block boundary does, so `Prize<br>2026` and `<p>Prize</p><p>2026</p>` state nothing: two lines that happen to sit next to each other are not one phrase.
A prize name in a script that separates words with spaces must not run into another word, so `National Book Award {year}` is not stated by `International Book Award 2026`; Japanese and Chinese set words without spaces, so `新書大賞` stays an occurrence inside 「新書大賞2026」.
The page must state the phrase at least once, every occurrence must state the same year, and that year must be `award_year`; a newer year refuses the page as superseded, as before.
It cannot be combined with `award_year_selector`.
The declared year is aged against the reference date as before.

`award_rows_container` is a class selector naming the one element that holds the rows.
It must match exactly one visible element, or the page is refused with `award_rows_container`.
Rows are counted only inside it, and no heading inside it or inside a row ends anything.
It replaces `award_category_heading`, and cannot be combined with it, with `award_additional_category_headings` or with `award_category_label_element`.

`award_row_fields` is an object `{"title": <selector>, "author": <selector>}`.
Each selector is an element name or a class selector, and the author may list alternatives separated by commas, `h5, .name`, for a page that marks its authors up two ways.
A field selector is matched relative to the row only: a chain step may name an element inside the row, never the row itself or an element above it.
So `.book` and `.meta > .book` can name a row's title, while `.row > .book` and `.edition > .row > .book` match nothing and refuse the page, live and in replay alike, because the replay page does not keep what sits above the row.
In each row exactly one visible element must match each field, with visible text; a missing, doubled, blank or nested field refuses the page, and so does a row that holds another row.
Text outside the two elements, such as the series, is part of neither.
A field's text runs across phrasing markup, so `Learn C<code>++</code> Today` is one title, and furigana in `<rt>` and `<rp>` is not part of it, so `<ruby>漢<rt>かん</rt>字</ruby>` reads `漢字`.
Rows read by `award_row_format` keep the text rules they had.
The author text is split into names as before, by punctuation and the declared `award_author_conjunction`.
Such rows are unranked and carry no identifier, so a mention that supplies a rank or an ISBN is refused.
It replaces `award_row_format`, and cannot be combined with it, with `award_row_split_first` or with `award_row_title_element`.

`award_expected_row_count` stays required and exact.
The replay page keeps the page heading, the prize phrase with its year as a heading of its own, and the container with each row and its two field elements as the page set them, with the field texts only; the lead paragraphs and the review prose are dropped.
Rows and fields are not rebuilt from the selectors: a row is replayed as the element the page used, and each field as the elements from the row down to it, so the author alternative that matched is the one replayed and a table cell stays a cell of its row.
A page title inside the container is replayed inside that one container.
An element that is both the page title and the year label is replayed once, with its text once.
The replay page keeps the classes the page set on `<html>` and `<body>`, so a container that is the body, or a container chain that runs through it, matches the replay page as it matched the live one.

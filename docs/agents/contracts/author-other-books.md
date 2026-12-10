# The card line «Другие книги автора» (#1202)

A review card can carry the line «Другие книги автора».
It recalls what the editor decided on the author's earlier books when she meets the author again.

## What it lists

Every other Candidate History record that shares at least one author with the card's book, one line each: the title, her latest decision or «без решения», and the date of that decision.
One shared author is enough: a co-author links the books.
Authors match on the same normalized author set Candidate identity uses, after today's admission rules (#854), applied to each part of a stored value split at «&» or a spaced «/»: a stored comma list names each of its people, and a credential such as «MD» names nobody, even in «MD & Ann Writer».
A placeholder or generic credit never links two books: «Varios autores», «VV. AA.», «VVAA», «AAVV», «Anónimo», «Various Authors», «Anonymous», «Unknown» and the like.
A record stored without a title shows the title its own card shows, taken from its identity key; a title is cleaned as on its card (an HTML entity such as `&hellip;` shows as «…»).

## What it leaves out

- The card's own book, and records merged into it.
- A record that forms a probable pair with the card's book: another record or edition of the same work, shown under «Другое издание» instead.
  Two records whose found Work Ages name the same catalogue work are such a pair (#1353), also when their author names are spelled differently.
  The shared work alone never withholds the card (#1374).
- A legacy record the review never shows because its source is not eligible, such as an Audible course.
- A record found only in the excluded history.

A book hidden from the review is still listed.
With no other book of the author the card has no such line.

## Order and dates

Decided books come first, then undecided ones, each group by title, ignoring case.
The date is that of the latest decision-log entry (#1053) with the status, note and return date the book has now; with no such entry, or one without a valid date, the line has no date.
The log adds dates only, so it never changes the order.

The rules live in `autoscout/author_other_books.py`; quote them from there or from the card, never from memory.

## Answering the editor

On a question about the line («Почему тут эта книга?», «Почему нет моей прошлой книги этого автора?»), read the answer from the card and explain it from the rules above: the shared author, or why a book is left out.
Answer in Russian, following the normal editor output contract: no local paths, file or field names, or other internals.

A remote client reads the line from the review cards as the field `author_other_books`, a list of the same lines; it is `[]` when the card has none.

## What it decides

Nothing.
The line is display only: it copies no decision to the card's book, and nothing is recorded from it.
A decision on the card's book follows the editor-feedback protocol as anywhere else in the review.

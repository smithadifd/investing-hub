# The page on one symbol

`hub material SYMBOL [--db PATH] [--mv-analyst-root R] [--week-ahead-root R]` prints what the hub
already knows about one symbol, for a conversation about it. It proposes nothing: it reads no level
out of a source, compares no quoted number, ranks nothing and calls no model. A level exists only
when the owner has set it, with `hub ic`.

**The output is private.** It holds the owner's own thesis text and watchlist names. It belongs in
the room where it was asked for, not in a log, a scheduled job, an issue or a pull request.

Run it from the instance directory. It writes nothing, needs no token and no migration, and opens
the store for reading only. The symbol is put in upper case and must be one that `hub levels`
covers: a plain ticker, a share class with a hyphen, or a foreign listing with a dot suffix. In the
pack and in the log of writes it must match in full, so write it the way the app does.

## The page

The first line is the age of the pack. Then come five sections, always all of them, in this order.

1. **Thesis.** The thesis text of each watchlist item, whole. Then each view of a thesis document
   that names the symbol in its `Watching:` line or in a `Confirms when` or `Contradicts when` line:
   title, claim, all lines of these three kinds, the document and the date of its latest revision.
   Malformed views that contain the symbol, and views marked `Weight: skip`, are counted, not shown.
2. **Last changes.** Writes to the app that are still `pending` or `unknown` come first, with that
   word; then the five newest applied ones. A line holds the date, the kind of action and the names
   of the fields that were sent, never a value. Then the three newest revisions of each document
   named in section 1. A write that nothing ties to a symbol, such as the removal of an event that
   the hub did not add, is counted in one line.
3. **Levels.** What `hub levels SYMBOL --titles` prints (`docs/levels.md`), from the same functions.
   The price source is asked at most once, and only when a level can be compared.
4. **Recent firings.** Name and time, newest first, at most ten. The pack lists only the last days.
   A firing of an alert on a ratio that has the symbol's name is marked as such.
5. **Open points.** The open calls of the weekly analysis (`ledger/calls.md`) and of the podcasts
   (`index/calls.md`) that write the ticker: whole, with source, date and resolve-by date where one
   is stated, newest first, at most ten. The full analyses are not searched, nor company names.

Every line of a source's text starts with `>`, and characters that could disturb a terminal are
shown as escapes. A line without that mark is the hub's own; short names in it, a document's slug among
them, are in quotes.

## Which texts name the symbol

A text names the symbol when it holds it as a whole word in upper case, or with `$` before it. A
symbol of one or two letters counts only with `$`, because it is also a word; the tickers of a
`Watching:` or condition line that the parser reads count without it. `QQZ-B` and `QQZ.B` are the
same symbol in a text. A longer ticker is another symbol: `ABC` is not found in `ABCD`, `ABC-B`,
`ABC.TO` or `ABC=F`.

## "none" and "not read"

"none" means that the source was read and holds nothing about the symbol. "not read" comes with a
reason and means that nothing is known about what it holds: no pack, no store, a missing folder or
file, a file without its table of calls, or rows that contain the symbol and cannot be read, for
example because a `|` inside the call makes it unclear where the call ends. A row of the weekly
ledger with more cells than its table is such a row whatever its status cell says. An unresolved row
that stands outside the table, after its end, counts as one that cannot be read, with or without a
date; an undated line of another table in the file does not.

The podcast index counts as read only when it has all three open sections ("Overdue", "Open, with a
resolution date", "Open, with no resolution date"), each with its table header; an empty "Overdue"
holds the line `None.` in its place.

A row of the recent firings without a readable symbol may be about this symbol, so it is counted as
not read. A firing whose symbol is null is one on a ratio (`docs/levels.md`) and is not counted.

| Case | Exit |
|---|---|
| the page, also with empty sections | 0 |
| nothing known about the symbol; one line says so | 0 |
| a part could not be read, or the price source gave no answer; the rest is printed | 1 |
| wrong arguments, or a symbol that `hub levels` does not cover | 2 |

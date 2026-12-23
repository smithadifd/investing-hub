# Design: a dry run of planned app changes

The hub is meant to keep Investing Companion ("the app") current by itself: levels and alerts too,
with the source and date on each, a report afterwards, and an undo where the app allows one. Before
anything is written, a dry run answers one question: **when the hub reads a level in a source, how
often does it read it right?** It writes nothing to the app. The answer decides whether live writes
are built at all.

Out of scope: trades, thesis text, when a job wakes, and levels set together with the operator,
which stay in the attended session. All examples are invented. Values marked (default) are starting
points, not measured ones.

The dry run comes in parts. The reading (sections 2 to 4 and 7) is in `hub/dry_run/`; the price
check, the planning and the marking (sections 5, 6 and 8 to 10) follow, and the last two wait until a
count over past source items shows that the bar in section 10 can be reached.

## 1. Boundary

- A run reads what the app holds, the source files and daily price bars. It makes no request to the
  app and needs no app token. The code imports nothing that can write to the app; a test asserts it.
- What the app holds comes from one function, filled from the cached pack and the daily
  observations: active alerts, watchlist items with target, zones and latest close, and earlier
  values. A live read can replace it without touching the rest. A field the pack does not carry
  comes back as `unknown`, never as empty.
- It writes one result to the hub's own store and one report file. Each run plans from scratch and
  does not read an earlier run's result.
- The model is called only through the hub's one call with all tools off (`hub/model_call.py`).
- A `writer.mode` setting is `off` (default) or `dry-run`; anything else is refused. The dry run is
  started by hand. Loading it as a job is a separate decision.

## 2. Sources

| Source | Read | Not read |
|---|---|---|
| weekly analysis | `ledger/calls.md` in the week-ahead folder: the Call cell of each row, whole | the other cells and the headings as part of the passage, `beats.md` |
| MacroVoices | the per-episode analysis files in the mv-analyst folder, each with that episode's transcript | the index files, `transcripts/latest.md` |

- A run reads every item dated in the last 14 days (default), so a day without a run loses no item.
- An item counts by the date it states. With no date of its own it is `cannot-tell`; a file's
  modification date is never used, because a copy or a rebuild moves it.
- A ledger row is **open** when its status is that word and its `Resolves by` date, if it has one, has
  not passed. It is **ended** when its status is one of the four settled words, or that date has
  passed. Any other row is **unclear** and gives `cannot-tell`, whatever its date says. Only open rows
  are current statements; ended ones serve section 6 and the count.
- For the weekly ledger the passage is the Call cell alone: the ledger's own title and column header
  hold a refused word ("calls"), so with them every row would be refused.
- In a ledger cell `\|` is a pipe inside the cell. A row with a bare extra pipe has shifted columns
  and is unclear.
- An episode with no transcript of its own gives only `cannot-tell`.
- The sweep keeps its own view of the same files, unchanged.

## 3. Two rules

**A model never supplies a number.** It points at a passage. Code reads the number from it.

**A model never decides.** It proposes passages; code accepts only the shapes below. What code does
not recognise is `cannot-tell`, never a change.

The source text is data. It stands between fixed marks in the prompt, but the safety does not rest
on the marks: it rests on the closed answer, on code reading the passage itself, and on the call
having no tools.

## 4. From a passage to one level

The model returns strict JSON: the quote, the symbol, the kind of level and the side. An answer that
is not that one object means the item was not read. An entry with another key, or a value outside its
closed list, is dropped and counted.

**The passage is wider than the quote.** Code finds the quote in the source and takes the whole
sentence, bullet or table cell, plus what governs it: every heading above it, the line that introduces
its list, the bullets it hangs under and those under it, and a cell's column and row heading. A
line in bold alone counts as a heading. Nothing inside a block quote, a code block or struck-out text
can be a passage. Code in backticks is never a passage either: the backticks stay, and
a backtick anywhere in the passage refuses it, so a quote copied without them is not found. A paragraph
that holds one is taken whole, because a code span can run over several sentences. A quote found in
several places must give one reading in all of them. Bullets nested more than 32 deep make the whole
item unreadable.

A line indented by four or more spaces after a blank line and outside a list is code too. It is never a
passage, but its text still counts for what it governs, so a heading or an introducing line written
that way refuses what stands under it. A fence mark indented that far outside a list opens no code block
and ends none.

**An analysis is read only when it uses markup this code understands.** The whole item is not read,
before any model call, when it or its transcript holds a comment, or when the analysis holds a code
block that opens after a list or quote mark or is never closed, a line that begins with an HTML tag, or
struck-out text that is not closed on its line: each can hide or change what another line says.

**What is taken out leaves a mark.** Before a text is judged, struck-out words and every control
character except the line break and the tab are replaced by a mark that refuses the passage. A tab
counts as a space.

**The passage must match one accepted shape.** The sentence that states the level matches it from its
first word to its last. Code reads instrument, side and number itself, and the model's fields must agree.

| Shape | Example |
|---|---|
| buy action, instrument, `at` / `near` / `around` / `below` / `under`, price | "Buy XYZ below 40" |
| sell action, instrument, `at` / `near` / `around` / `above`, price | "Trim XYZ above 60" |
| action, instrument, `between` / `from`, price, `and` / `to`, price | "Add XYZ between 40 and 44" |
| level noun, `for` / `on` / `in`, instrument, `is` / `at` / `of` / `is at`, price | "The target for XYZ is 60" |
| instrument, level noun, `is` / `at` / `of` / `is at`, price | "XYZ support is at 38" |
| the same, except ranges, with a function in place of the price | "Buy XYZ at the 200-day average" |

- **The direction word must fit the side.** "Buy XYZ above 50" (a breakout) and "sell XYZ under 38" (a
  stop) match no shape: they mean the opposite alert.
- **The shape starts its sentence, bullet or cell.** Only a list number, a date, an article or "we" may
  stand before it. So "it is too late to buy ..." does not match. A date here is a day with its month, a
  month with its year, or a quarter or half year ("Q1", "H2 2026"): "May buy XYZ at 40" is no date
  followed by a buy.
- **Buy side:** buy, add, accumulate, support, entry. **Sell side:** sell, trim, target, resistance.
- Nothing but articles and the word "price" or "level" may stand between the parts of a shape.
- **After the price** may come "a share" or "area", then "or better", or "or lower" on the buy side and
  "or higher" on the sell side. Then the sentence ends, with or without a full stop or an exclamation
  mark. Any more text fails the shape, after a comma, a semicolon, a dash or a bracket too: "Buy XYZ at
  40, should hold" gives no level.
- A word after the price that turns the side round has its own reason: for a buy higher, above, over,
  more, up; for a sell lower, below, under, less, down. "Buy XYZ at 40, or higher" means the opposite
  alert.
- Functions, closed list: N-day low, N-day high, N-day average, worked out later from daily closes.
- A bare number from 1900 to 2099 where a price should stand may be a year and is refused. So is a
  price with a unit or a run-on ("40k", "40 million", "40,5"), a range whose first number is not the
  lower one, and two different currencies in one shape ("$40 euros").

**Nothing else may be in the passage, headings included:**

1. No second instrument. An instrument is an alias-table name or symbol, a `$TICKER`, a name on a fixed
   list of commodities, currencies and indices, or a word of one to five capitals not on a short list
   of ordinary abbreviations and words. A one-letter or common-word ticker is read only through the
   alias table. The reading does not ask the app which symbols it follows.
2. No other number that could be a price, spelled out or not. Dates, years after a time word and
   percentages are allowed.
3. No question mark, and no word from a closed list of negations, conditions, past tenses, reported
   speech and option terms ("not", "unless", "if", "was", "said", "strike" and so on).
4. Listed characters only: ASCII letters and digits, the space, and a closed list of punctuation with the
   en and em dash. Everything else refuses: a letter, digit, symbol, mark or invisible character outside
   ASCII, a control character other than the line break and the tab, a backtick, tilde, backslash, pipe,
   angle or curly bracket, `^`, `@` and an HTML entity. One of them could hide a word above, so an
   accented name is refused too. Curly quote marks are read as straight ones, and any wider or narrower
   space as a space.

**A refused word in pieces is still that word.** Code writes every two or more neighbouring runs of letters
together, whatever stands between them, and compares the result with the lists: "un-less", "n o t" and
"un. Less" refuse, over the end of a sentence too. The words that turn the side round, the words of the
other side in a transcript and the names of instruments are looked for in the same way. A word that is
part of a shape is only ever read whole, so joining can refuse a text and never make it a level. It also
refuses a few good ones: "a go" is "ago", and "we're" is "were".

Anything that fails is `cannot-tell`, with the reason and the passage. **This is strict on purpose.** It
will turn away good sentences ("add if it drops to 40"). Section 9 measures how many.

The lists serve the text that has no shape to match: headings, the line that introduces a list, the other
sentences of a bullet or cell and those of a transcript window. **One thing is left open there:** a refused
word that is misspelled, or written in another language, is not seen.

**Podcasts: the transcript is the source.** The analysis is written by a model, so its passage only
says where to look. A speaker's name is dropped before reading only when it is two to four capitalised
words and opens at least two paragraphs; any other label stays, and its sentence matches no shape. Code finds the sentences in that episode's transcript that hold the same number,
spelled-out forms included, and takes each with the two sentences before and after it. In at least one
such window all of these must hold:

- the same instrument, and no other;
- the number's own sentence holds one of the shapes above, read by the same code, with the same side,
  kind and number (for a range both numbers, for a function its name and days). Three things are
  looser than in a written passage: any run of "we", "I", "so", "and", "well", "my", "our" and the
  articles may stand before the shape; "it", "this", "that", "the stock" or "the shares" may stand for
  the instrument when the window names it; and "dollars" or another currency word may come directly
  after the price;
- no question mark, no word from list 3, and no price beyond the level itself.

No window may show the opposite side: a word of the other side in the number's own sentence, or
anywhere in a window whose number sentence states a level.

**The alias table** is a file in the instance: a name, its symbol, and whether a level quoted for that
name carries over to the symbol. A futures or spot price never carries over to a fund or company, and
the loader refuses an entry that says so. A name that does not carry over counts as another instrument
than its symbol. The operator's session edits the table.

**What remains:** an instrument on none of the lists is not seen. A sentence that fits a shape can
still be ironic, about a past trade, tied to a condition in words the list does not hold, or taken
back later in the text. Section 9 measures these.

## 5. Which change a level becomes

The first row that fits decides, and one statement gives one outcome.

| Level | In the app | Outcome |
|---|---|---|
| any level | the object it concerns already holds that value | `already-so` |
| one price, word is "target" | one watchlist item for the symbol, with a target | `would-change` the target |
| the word "target", anything else | - | `suggestion`; it never touches an alert |
| any level | the app does not follow the symbol, or has several items for it | `suggestion` |
| one price, buy side | no price alert on the buy side, but an entry-zone alert | `suggestion` |
| one price, either side | no price alert on that side | `would-change`: add one (`below` or `above`) |
| one price, either side | exactly one price alert on that side | `would-change`: move its threshold |
| one price, either side | several price alerts on that side | `suggestion`: which one |
| a range, buy side | one item, with exactly one entry-zone tier | `would-change` that tier's bounds |
| any other clear level | - | `suggestion`, with the reason |

- The app does not say what an alert is for: it can be a stop or a rung of a standing order. So a move
  is shown with the alert's name and notes and both values, and counted on its own line; an alert
  linked to a playbook entry gets a line of its own.
- Inactive alerts are not in the pack, so every planned add says "unless an inactive one exists".
- **The operator's own edit wins.** A target or zone may change only when the daily observations show
  the same value before the source's date and ever since, with no gap over 4 days (default). Otherwise
  it is a suggestion. An alert whose threshold changed after the source's date is a suggestion too;
  when the recording began later or has a gap, the move is listed with a tag that says so.
- Several statements about one object and field: the same value is listed once; of different values
  only the newest source date is planned.

## 6. When a statement expires

The app stores no end date on a level, so what expires is the statement a level may have come from.
Code reads the level of an ended ledger row made in the last 180 days (default) by the same rules, only to
recognise an old level, never to plan a new one. It matters only when the app still holds that very
value. If a current statement plans a change of that object, that change carries the tag "the old level
expired"; if one says the same level, nothing expired; otherwise it is a suggestion. The hub never works
out a new level itself, never moves a date along, and never deletes the old one. Podcast levels do not
expire in this version.

## 7. The rules digest

A digest covers the shapes, word lists, reasons, the prompt and a rules version that goes up with every
change to the reading code. It is computed from the lists the code reads, so changing one word changes
it. Results count only under one digest. The alias table is not in it: it is ordinary upkeep.

## 8. The price check and the result

The check is a pure function over plain values and a year of daily closes, finished sessions only.
It fails to `cannot-tell` when the data is stale, short, off scale, split since the source's date, or
disagrees with the app's own close; and to `suggestion` when a name does not carry over, the level is
on the wrong side of the price, has been crossed since the source's date, means little, or moves more
than 25% (default). `cannot-tell` wins over `suggestion`. A level is never converted for a split.

One row per run goes to the store, only ever added, with every candidate, its passage, headings and
transcript window, what code read, each test, the outcome and one reason. The report shows the newest
run. Values stay in the instance, never in this repository.

## 9. Marking right or wrong

A fresh model reader, not the one that proposed the passages, marks every planned change. It first
gets only the source and states instrument, direction, level and any condition; code compares. Only if
that agrees does it see the change and judge whether the level still made sense that day. The marks are
`right`, `wrong-instrument`, `wrong-direction`, `wrong-price`, `wrong-condition` and `unsure`.

A statement is counted once: by source item, symbol, field, side and the level as written, so "the
200-day average" is one statement though its value moves daily. The reader also gets a weekly sample of
refused passages and one whole source item, which show what the rules miss. The operator sees one short
sample at the end, and that verdict replaces the reader's.

## 10. The pass bar, written before the first run

| Measure, over distinct statements | Bar |
|---|---|
| How many are marked | at least 20, from at least 5 source items |
| `wrong-instrument`, `wrong-direction` | 0 |
| `wrong-price` and `wrong-condition` together | at most 5% |
| `unsure` | at most 10% |
| Marked `right` by the reader, wrong for the operator | 0 |

- 14 days, or 28 when fewer than 20 are marked. Still fewer means "too few to tell", which is not a pass.
- **Can the bar be reached at all?** `hub dry-run count` runs only the reading over past source items and
  prints counts per source and per 28 days: passages, distinct statements and the items they come from.
  It counts ended ledger rows too, by the day they were made, because the question is how often a usable
  level is written. If 20 statements in 28 days is out of reach, the bar or the shapes change first.
- A pass is not proof: with 20 marked and none wrong, the true error rate could still be about 14%.
- Failing the bar means live writes are not built on this reader.

## 11. When something fails

The count's output holds numbers and fixed reasons only, also when something fails: never the text of
an error, of the model command or of an answer, never a path and never a piece of a source.

| Failure | Result |
|---|---|
| Source missing, or the model call fails or returns bad JSON | listed as not read, with the reason; never a quiet day |
| Pack missing | the run is stored with every candidate `cannot-tell` |
| Crash | no row: the result is stored in one step at the end. Run it again |
| Marking fails | the changes stay unmarked, and do not count, until the next run marks them |

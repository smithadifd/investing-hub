# The levels report

`hub levels SYMBOL [--titles] [--db PATH]` lists the levels the cached context pack holds for one
symbol and states facts about each against a year of daily closes. It does not judge a level and
never puts another number in its place. It writes nothing and needs no token. It asks the price
source once, and only when at least one level can be compared. Three other forms, `--check`,
`--stale` and `--leave`, keep notes on levels from before a split: see "Notes on levels from before
a split" below.

Run it from the instance directory. The symbol is compared in upper case and must match in full;
write it the way IC does. Watchlist names and zone tiers are printed only with `--titles`; theses,
notes, alert names, quantities and account names never are.

## What is listed and what is compared

- A watchlist item's target and each of its entry zones. A zone can have one bound: "up to X" or
  "from X". The pack does not store whether a target or zone is meant for buying or selling, so
  the report says "side not stored".
- Alerts of the types `above`, `below`, `crosses_above` and `crosses_below`, with their threshold.
  An `entry_zone` alert is listed as following a zone; every other type is "not a price level".
- For an alert on a ratio the pack puts the ratio's name where the symbol goes. A recent trigger
  of the alert settles which it is. Without one, the alert is compared, with a warning, only when
  the pack has the symbol in a watchlist or a position; otherwise it is only listed.
  When an alert has several trigger rows, one without a symbol makes it a ratio; without such a
  row, one that names the symbol makes it the stock; with neither, it is not compared.
- Covered symbols are plain tickers, share classes and units with a hyphen (one or two letters),
  and foreign listings with a dot suffix (one to four letters). Levels of any other symbol, such
  as a currency pair, are listed and not compared.
- A value that is no usable number, or a zone whose low is not below its high, "cannot be read".
  Rows without a readable symbol are counted in one line.
- Text in the place of a price is printed as "text, not shown", and a type of alert that is no
  plain lower-case name as "a condition that cannot be shown", because either may be somebody's
  own words.

## The facts

- **Distance**: the level minus the latest finished close, in price and in percent of that close.
  For a zone it is the nearest bound, or "inside", bounds included.
- **Last reached**: the newest day whose close equals the level, or before which the close was on
  its other side. A zone is reached by a close inside it or by a jump over all of it. When the
  level was passed with a session without a close in between, both dates are printed. Sessions
  without a close since then are named, because the level may have been reached on one of them.
- **Splits**: every split event of the year gets a line, because closes are adjusted for splits
  and a stored level is not.

These are closes only. IC's alerts also look at the day's high and low, so an alert may have fired
on a day the report does not name.

A level is called stale for a split only when the recorded packs prove that it stood before it:
starting at the newest recorded pack and going back without a break, each holds the same item with
the same value, and the oldest of these is dated before the split. The way back also stops at a
recorded pack whose content does not have the form in which packs are recorded, so nothing behind
it counts as proof. The recorded packs come from
`hub ic pull --scheduled` and are kept for 60 days by default (`docs/pack-pull.md`). Without that
proof the report says that it is not stored whether the level was set before or after the split.
It never works out an adjusted level.

A split's date is in its exchange's own time zone, which the report does not know. A recorded pack
is therefore dated at UTC+14, the latest date anywhere. The cached pack is dated the other way, at
UTC-12, the earliest date anywhere: unless that date is after the split's, the pack may be older
than the split and the level corrected since, and the report says "stale as of the pack".

## Notes on levels from before a split

A split changes the price and leaves a stored level as it was, and no alert in the app says so.
These forms find such levels and keep a note of each until it is settled:

```bash
hub levels --check [--max N]   # ask about the splits of every symbol with a level to compare
hub levels --stale [--titles]  # list the open notes, and the symbols the last run did not check
hub levels --leave ID          # close one note: the level stays as it is
```

`--check` is run by hand; nothing schedules it. It makes one request for each symbol, with one
second between two. The other two make no network call. All three take `--db PATH`, need no token,
need a store at migration 0017 and write only to three tables of that store, never to the app.

### What a note means

A note says that a level "may be from before the split on DATE". It is about one level, one stored
value and one split, and it is made only when the report would call the level plainly stale for
that split: recorded packs prove that it stood before it, and the cached pack was made after it.
The note names the date of the oldest pack that proves it, and keeps that date after the pack
history has moved on. It never proposes another level.

- The app does not send the date on which a level was set. The recorded packs are the only proof.
- Proof reaches back only as far as the stored history: 60 days by default, and only packs from the
  scheduled pull. A level set earlier is proven from the oldest stored pack on. So run a check at
  least every few weeks; after a longer gap the proof for a split may be gone.
- "None known" is not "none". A split without proof makes no note; `--check` prints one line for it
  with "it is not stored whether the level was set before it".
- The same level, value and split never makes a second note, also after the first was closed or
  when the source corrects the ratio.

### Checked and not checked

A symbol counts as checked only after an answer whose split events could be read, and only when the
pack was made after each of those splits. Everything else is "not checked" with its reason, and the
date of the last good check stays what it was. When the pack may be older than a split, pull again
after 12:00 UTC on the day after the split and check again.

A symbol the source never finds, a share class written with a dot for example, stays "not checked"
in every run. Look at its levels by hand.

One run makes at most N requests (`--max`, 1 to 100, 40 by default) and also stops after three in a
row that were refused, timed out or found no connection. It says how many symbols it did not ask.
The next run goes on there: first the symbols that were never asked, then the one asked longest
ago. Only one check runs at a time.

### How a note ends

- **By itself**, when a pack newer than the note holds the row and the row no longer has this
  value: the level was changed or removed. A row with a level that cannot be read ends nothing, and
  neither does a row whose name occurs twice in the pack.
- **By `hub levels --leave ID`**, which records that the level is left as it is, with the time and
  the login name. ID is the number that `--stale` prints.

Both are final. When a newer pack does not hold the row at all, the note stays open with "not in
the pack of DATE". It is then not counted at session open, because the row was probably removed;
`--leave` closes it. The words go away when the row is back.

`--check` and `--stale` compare all open notes with the cached pack. `hub session-open` only prints
one line of counts from what is stored, and warns when a symbol of the last run has had no good
check for 14 days.

## Limits

- "No close for DATE" is judged by the New York calendar. For a symbol with a dot suffix the
  report adds that the exchange may have been closed.
- A session missing from the closes in December 2025 is not seen, because the calendar starts in
  2026.

## Exit codes

The first line of the report is the age of the pack; an old pack is still reported.

| Case | Exit |
|---|---|
| levels with their facts, also when the last session has no close | 0 |
| no level and no active alert for the symbol, or nothing that can be compared (no request) | 0 |
| no pack, or one that cannot be read | 1 |
| `watchlist_targets` or `active_alerts` is missing or not a list; the other is still reported | 1 |
| no finished close; the levels are listed without facts | 1 |
| `--check`, `--stale` or `--leave` without a store, or with one below migration 0017 | 1 |
| `--check`: every symbol was checked, or there is none to ask about | 0 |
| `--check`: a symbol was not checked or not asked; everything found is stored and printed | 1 |
| `--check` without a usable pack, or while another check runs (no request, nothing stored) | 1 |
| `--stale`, with or without notes; without a usable pack it says "not compared with a pack" | 0 |
| `--leave` with a number that no open note has | 1 |
| forms that do not go together, or a number that is out of range | 2 |

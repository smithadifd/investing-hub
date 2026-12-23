# The levels report

`hub levels SYMBOL [--titles] [--db PATH]` lists the levels the cached context pack holds for one
symbol and states facts about each against a year of daily closes. It does not judge a level and
never puts another number in its place. It writes nothing and needs no token. It asks the price
source once, and only when at least one level can be compared.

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
- Covered symbols are plain tickers, share classes and units with a hyphen (one or two letters),
  and foreign listings with a dot suffix (one to four letters). Levels of any other symbol, such
  as a currency pair, are listed and not compared.
- A value that is no usable number, or a zone whose low is not below its high, "cannot be read".
  Rows without a readable symbol are counted in one line.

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
the same value, and the oldest of these is dated before the split. The recorded packs come from
`hub ic pull --scheduled` and are kept for 60 days by default (`docs/pack-pull.md`). Without that
proof the report says that it is not stored whether the level was set before or after the split.
It never works out an adjusted level.

A split's date is in its exchange's own time zone, which the report does not know. A recorded pack
is therefore dated at UTC+14, the latest date anywhere. The cached pack is dated the other way, at
UTC-12, the earliest date anywhere: unless that date is after the split's, the pack may be older
than the split and the level corrected since, and the report says "stale as of the pack".

## Limits

- "No close for DATE" is judged by the New York calendar. For a symbol with a dot suffix the
  report adds that the exchange may have been closed.
- A session missing from the closes in December 2025 is not seen, because the calendar starts in
  2026.

## Exit codes

The first line is the age of the pack; an old pack is still reported.

| Case | Exit |
|---|---|
| levels with their facts, also when the last session has no close | 0 |
| no level and no active alert for the symbol, or nothing that can be compared (no request) | 0 |
| no pack, or one that cannot be read | 1 |
| `watchlist_targets` or `active_alerts` is missing or not a list; the other is still reported | 1 |
| no finished close; the levels are listed without facts | 1 |

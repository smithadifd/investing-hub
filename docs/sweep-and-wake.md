# The sweep and the wake

Covers `hub sweep` (coverage, the run record, reruns, refusal counts) and `hub wake` (landings, the
quiet wait, the daily run, exit codes). The rules AGENTS.md keeps on it are not repeated here.

`hub sweep` (`--db PATH`, `--date D` default today in the machine's time zone, `--out-dir DIR`
default `out/sweep`, and the three producer root overrides) is deterministic: no model, no
network. A real run holds the lock it shares with `hub wake`: `data/wake.lock` in the instance
directory (the one the command runs in), whatever `--db` says, because both write the same output
files; a missing `data/` folder is made. While a wake runs it waits up to 60 seconds, then says so
and exits 1. It reads the cached pack (`data/ic`), the store and the producers' files, and says
what it checked before what it found. The coverage block comes first: the pack (fresh, stale with
its age, or missing), the thesis documents (how many gave views; skipped on purpose, malformed or
unavailable, by slug), held symbols with no view that watches them, views with no visible held or
watched item (the pack shows a watchlist item only when it has a target or entry zones), the
pack's limits (twenty firings over seven days, thirty events over fourteen days, names not
comparable), each producer (reached or not, newest artifact) and IC writes left `unknown`. Each
check is `ok`, `limited` or `not-run` with a reason (a producer with refused candidates is
`not-run`: the cursor moved past them). Coverage is `complete` only when every check ran; any
`not-run` check makes it `incomplete`; a sweep that cannot open the store or write its run record
is `failed` and exits 1 (complete and incomplete exit 0). A missing pack is never "nothing held".
Activity (`active` or `quiet`) is set by the read, never by the sweep, and the store refuses
`quiet` beside anything but complete coverage. A real run consumes the producers, records coverage
gaps (an unmapped holding, a thesis document that gives no view or has malformed views, one that
cannot be read, an `unknown` write) through `store.record_finding` with a low score, stores the
run in `sweep_runs` as `sweep-<date>` with its observations, and candidate outcomes in append-only
`sweep_reads`, all in the consume transaction. A store failure or a crash before commit rolls back
the findings, beats, cursor, reads and run, so a retry reads the same records and refusals. An
unexpected producer read or hook exception rolls back consume, then records an incomplete run with
every producer `not-run` and its exception reason. If that fallback cannot be recorded, the sweep
fails; process interruptions propagate after rollback without a run record. After commit it writes
`out/sweep/<date>.md` and `<date>.json`; a stopped file write is repaired by a rerun. A rerun for
the same date replaces the run row and files; its comparison baseline stays the newest earlier
run. Candidate outcomes are immutable rows keyed by date, producer, outcome, reason and
content-copy key. Refusal counts come only from these rows, so a same-day source fix does not
erase earlier refusals. Summaries separate earlier refusals from this run's refusals. Counting
measures content multiplicity, not arrivals: each date keeps the highest number of identical
copies seen in a committed read. Queue keys use inbox basename, raw line bytes and whole-file copy
number, not cursor position or inode; other producers use evidence without its timestamp, source
id and copy number. An undetected queue rewrite remains an under-read; replays add no evidence.
The fallback writes only the run row and preserves prior reads. `--dry-run` merges stored rows
with preview outcomes by the same tuple in memory and writes nothing: no consume, no finding, no
run, no file. In the same transaction a real run stores what the daily read needs (migration
0012): the theme-axis state of each slug on the positions board, from the board's structured
fields and never the truncated summary (`theme_axes` on the run, keyed by slug), and `read_inputs`
on the run (the views, and the fresh pack's held symbols, events, firings and playbook triggers).
A run that did not read mv-analyst whole stores no theme state. `hub read write` adds the theme
state it saw to `read_inputs` (`themes_seen`), and a rerun of the sweep for that date keeps it. A
read compares each slug of the board with what the last read of the newest earlier date saw, so a
change is found once, by the first read of a whole run after it. A slug that no earlier read saw is
compared with the newest state an earlier date's sweep stored. A read of a date older than one
whose board a read already saw does not run the themes check and stores no `themes_seen`: the later
read was compared across that date, so the change could be found twice. Its `themes` check is
`not-run` and names the later read; the rest of the read is composed as always. Not found: a board
position that no read saw, or that only such an older read could have seen, and a move back, within
one date, to where that date's reads began. Two moves within one date are found as two changes from
where the date began.

`hub wake` (`--db PATH`, the three producer root overrides, `--dry-run`) is made for a scheduler to
run often; this repository schedules nothing. It reads the "finished" markers in `state/done/` of
the two sources that wake the hub, week-ahead (`YYYY-MM-DD`) and mv-analyst (`mv<episode>`), and
runs the one step that exists today, the sweep, for each analysis that has landed. It uses no
model, no network and no token, and never calls `hub read`. A landing is a marker name with its
exact content, so a redone analysis is a new landing and a marker put back unchanged is not. The
open and failed landings of a redone item become `superseded`. When a marker goes back to content
the hub already knows, that landing counts again: a superseded one is open again, with its own
landing time, attempts, used attempt and alert date; a done or baseline one stays as it is; and the
other open or failed landings of the item become superseded. The
first wake of each source stores the markers already there as `baseline`; they are never processed
one by one. A sweep starts only when no marker and no file the hub reads has changed for 20 minutes
in either source. A landing older than 3 hours, or a daily run still due at 12:00, gets one attempt
without that wait, and that attempt counts only for the landings past the limit and, from 12:00,
for the daily run. From 09:15 local time a daily run is due until one is done for that date;
missed days are not made up. A landing is done only when the sweep was recorded with its files, its
source was read completely (every file present, the producer's status `ok` or `empty`) and nothing
changed while reading; a daily run needs that of both sources. Anything else is a failed attempt,
stays due and is tried again at a later wake. One sweep serves everything due, recorded oldest
landing first, each with its own time and shown as `same day`, `next day` (within 3 hours) or `late`.
Exit 1 comes at the first failure of each landing, daily run or marker folder on a local date (the
date of the failure itself, not of the start of the wake), and 0 for its repeats that day, for waiting, and for a wake that finds the lock held. The findings a
sweep made from a half-written file stay in the store, so a later step that acts on findings must
say how it deals with that. State (migration 0015): `source_landings` (one row per landing),
`wake_steps` (one row per landing, daily run or unreadable marker folder, with its status) and
`wake_starts` (when each source started). "What is still due" is asked only through
`hub.wake.open_steps`. `hub session-open` prints at most one line per source and a `WARN` for the
job when no wake ran for 24 hours or today's daily run failed. `--dry-run` says what it would run
and what waits, takes no lock and writes nothing. Every other wake holds `data/wake.lock` (the
lock of `hub sweep`) for its whole run and writes its time into it; `hub session-open` reads that
time from the same file. With `digest.mode: preview` a wake also makes the change digest, which
`docs/change-digest.md` describes.

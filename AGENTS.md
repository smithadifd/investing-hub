# AGENTS.md — Investing Hub

Canonical, tool-agnostic and self-contained. `CLAUDE.md` imports this file; don't duplicate it there.

Backup posture: nightly `hub db backup` (the online `sqlite3` `.backup` API, integrity-checked, 7-day retention: the newest copy of each of the last 7 backup days, plus every copy from the newest day) of `data/hub.db` into `backups/`, plus the Time Machine layer that picks up `backups/`; GitHub holds only code, never data. The nightly schedule lives on the always-on Mac, outside this repo.
Restore procedure: run `hub db restore-check [backups/<file>]` (defaults to the newest backup; integrity, table list, row counts and newest revision against `data/hub.db`; exit 0 is PASS, a lagging backup is WARN, never a failure). To restore, stop anything using the store, copy the backup over `data/hub.db` and remove `data/hub.db-wal` and `data/hub.db-shm`.

Release class: continuous

## What Investing Hub is

The advisor and attention layer that pairs with Investing Companion (IC). IC owns live market
state; the hub owns the operator's theses, principles and profile and decides when something is
worth the operator's attention. Public template, private instance: the repo is machinery only.

The room session changes IC itself, directly: `hub ic ...` verbs apply each advisor action with
an `advisor:write` token, log it in `ic_writes` and post an IC receipt. There is no handoff step
(decided 2026-10-06).

Non-goals: the hub never executes trades, never writes to IC except through the logged `hub ic`
verbs, and never commits personal data.

## Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.12 |
| CLI | `argparse`, one `hub` entry point |
| Store | stdlib `sqlite3`, numbered SQL migrations, no ORM |
| Dependencies | `PyYAML` (reads `config.yaml`); HTTP uses stdlib `urllib` |
| Lint / format | `ruff` |
| Tests | `pytest` |
| CI | GitHub Actions, `ubuntu-latest` |

## Commands

```bash
pip install -e .[dev]      # install with dev tools
hub --help                 # list the command surface
ruff check .               # lint
ruff format --check .      # format check
pytest                     # tests (synthetic data only)
hub db init                # create data/hub.db and apply migrations (safe to re-run)
hub db migrate             # apply pending migrations to an existing database
hub db backup              # online backup into backups/, integrity-checked, keeps the last 7 backup days
hub db restore-check [FILE]  # verify a backup (default: newest) against the live store; non-zero on FAIL
hub import claude-export DIR [--apply]  # claude.ai export as revision-1 documents; dry run by default
hub doc list [--titles]    # documents with latest revision, source and time; titles hidden unless asked
hub doc show SLUG [--revision N]  # print one revision's body (default latest)
hub doc revise SLUG --source-ref HANDLE [--body-file F] [--kind K] [--title T]  # append a session revision; body from F or stdin
hub custodian import FILE --custodian NAME --kind positions|transactions [--account L] [--as-of D] [--map H=F ...] [--apply]  # one CSV -> one custodian_snapshots row; dry run by default
hub custodian list         # snapshots: custodian, account, kind, as_of, imported_at, row count
hub producers list [--db PATH] [--mv-analyst-root R] [--week-ahead-root R] [--triage-queue-dir D]  # stage-0 candidates; a browse: writes nothing
hub ic pull [--max-age H] [--db PATH]  # fetch the context pack into data/ic/ (IC_API_TOKEN) and check recent IC writes against it; no-op if the cache is younger than H hours
hub ic pull --scheduled [--max-age H] [--db PATH]  # unattended pull: IC_PACK_TOKEN only, refuses a write-capable token, records observations
hub ic show [--counts]     # counts-only view of the cached context pack
hub session-open           # print the session status block; always exits 0, read-only
hub sweep [--date D] [--dry-run] [--titles]  # coverage first, then findings; out/sweep/<date>.md
hub wake [--dry-run]       # run the sweep when an analysis has landed, and once a day
hub read write [--date D] --model M [--dry-run]  # at most one read a day from sweep-<date>; out/reads/<date>.md
hub read send [--date D] [--dry-run]  # send out/reads/<date>.md once through the instance's sender (HUB_READ_SEND_CMD)
hub read send --date D --to-configured-destination [--dry-run]  # retry a failed read at the address configured now; refuses any other
hub read send settle DATE --sent|--not-sent [--by NAME]  # record by hand whether a pending or unknown read arrived; sends nothing
hub dry-run count --model M [--date D] [--periods N] [--aliases F]  # how often past source items state a level code can read; numbers only, writes nothing
hub ic alert add|modify|remove ...            # IC alerts (thresholds, --inactive and remove need --yes)
hub ic watchlist add-item|update-item|create ...  # watchlists and items
hub ic event add|update|remove ...            # calendar events
hub ic trade log SYMBOL --type T --quantity N --price P --yes  # log a trade (needs --yes)
hub ic trigger add|update|retire ...          # trigger-playbook standing orders
hub ic lesson add ... / hub ic ratio add ...  # lessons and ratios
hub ic writes [--limit N]  # the ic_writes log, newest first, with each applied write's pack state
hub ic writes settle ID --applied|--not-applied [--by NAME]  # record by hand what a pending or unknown write did; sends nothing
hub ic revert ID [--yes]   # undo one logged write (refuses if IC changed since)
```

`hub db init|migrate|backup` take `--db PATH` (default `data/hub.db`) and `backup` takes
`--backup-dir PATH` (default `backups/`); defaults are relative to the current directory, so run
them from the instance directory (the working directory that holds data/, backups/ and import/). They exit 1 with one line on stderr on failure.
`hub import claude-export` reads top-level `*.md` and `knowledge/*.md` (skipping the two IC
contract docs), keys each document by its relative path, and only adds documents not yet
stored, so re-running changes nothing; a file whose content changed is reported, never
re-imported. Its default is a dry run that writes nothing. `hub ic pull` calls the live IC API.

`hub ic pull --scheduled` is the pull for an unattended job. It reads its token from
`IC_PACK_TOKEN` (a `pack:read`-only token) and never from `IC_API_TOKEN`; if `IC_API_TOKEN` is set
in its environment it refuses. Before pulling it sends `GET /api/v1/alerts`, a read IC allows only
with `advisor:write`, and continues only on IC's exact missing-scope refusal (HTTP 403 with
`detail` `API token lacks the required scope`). Every other answer stops the run with
`refused (<reason>)`: `write-capable` (the read succeeded), `token-rejected` (401),
`forbidden-other` (any other 403), `no-answer` (timeout, no connection, unreadable reply) or
`unexpected-status`. It then needs a successful pack read. It needs an existing store with
migration 0009 (`--db PATH`, default `data/hub.db`). It commits the generation, content digest and
observations before publishing `pack-latest.json` and `pack-meta.json`. A stopped publication is
repaired on retry without recording or reporting changes again; the cache is only fresh when it
agrees with the newest committed generation and its digest. Publication holds a store writer lock
and refuses to overwrite a newer concurrent generation. Conflicting content with the same
`generated_at`, or a pack older than the newest recorded one, is refused without replacing the cache.
It prints the stored line and one line of counts (items, changes, unchanged, baselines,
rebaselined, unknown, ambiguous), never names or values. History is kept for
`pack_pull.history_days` (default 60, maximum 999999) days back from the newest generation;
an oversized setting is refused before fetching.
`--max-age H` (both forms) does nothing when the cached pack, aged from the older of its
`generated_at` and `fetched_at`, is younger than `H` hours and the pack file and its meta agree;
the scheduled form also needs that generation recorded, and it still checks the token first.

Observation rules (`hub/observations.py`): one row per alert and playbook trigger (keyed by
name) and per watchlist item (keyed by watchlist and symbol), or by the pack's `id` when a row
carries one. A change is reported only when the same key's previous-generation and current
observations are both known and differ. A first sighting, or a first sighting after a gap, is a
baseline. An item missing from a pack is not a removal. A key that occurs twice in one pack is
ambiguous and never compared. A changed definition (an alert's symbol, condition, threshold or
comparison period; a trigger's rule, action, tier or status; a watchlist item's target or zones)
is a new baseline, and so is the first pack that carries ids. Unknown, never a change: an alert
whose `last_checked_at` is missing, more than 24h older than the pack, or ahead of it; `armed`
with no `distance_percent`; a trigger signal of `armed` or none; zone statuses when
`latest_close` is missing, and a zone whose status is `unknown`.

`hub custodian import` takes `--db PATH`, reads `.csv` only (anything else exits 1; PDFs are not
parsed), skips lines above the header row, and matches headers case- and punctuation-insensitively
against synonym sets in `hub/custodian.py`. Required: transactions `date, action, symbol, quantity`;
positions `symbol, quantity`. A missing one exits 1 naming it, the file's headers and the
`--map 'header=field'` form. `--apply` needs an existing database and writes one snapshot
(`raw` = the file text, `mapping` = stored `--map` overrides, `source_ref` = the path relative
to the current working directory, else as given, `account` from `--account` or the `<account-label>` folder of the drop
layout, else none, `as_of` from `--as-of` or the newest date in a date column); a repeated
`--apply` import that produces the same `(custodian, kind, as_of, source_ref)` is a no-op. `hub custodian list` takes `--db PATH`
and reuses stored mappings when counting rows (ignoring trailing summary, total and disclaimer lines);
for a snapshot stored without an account it shows the label derived from `source_ref`, else `-`.
Drop layout: README "Custodian exports".

`hub doc list|show|revise` take `--db PATH`. `revise` appends a revision with `source_kind = session`
and prints `<slug> revision N (session)`; creating a new slug needs `--kind` (and `--kind`/`--title` on an existing slug are refused), and an empty body
is refused. Unknown slugs or revisions and other failures exit 1 with one line on stderr.

`hub session-open` (`--db PATH`, `--stale-days N`) prints one status block: a `now:` line (local
weekday, date, time and zone), pack age and versions, contract drift against IC's contract docs
(or `contract: in sync`), pending briefs, `recent IC writes (last 24h): N` with one line each,
documents not revised for `--stale-days` (default `session_open.stale_days`
in `config.yaml`, else 30), and one `WARN` line per problem. It warns when the cached pack is
older than `session_open.pack_warn_hours` (default 24), aged from the older of its
`generated_at` and `fetched_at`, and when `IC_PACK_TOKEN` is set in the session. It prints one
`WARN read delivery` line (date, delivery id and the command to run; no content, address or
sender error) for each read delivery left `pending`, `unknown` or `failed`, however old. It never writes
anything and always exits 0. `.claude/settings.json` runs it as the `SessionStart` hook, so its
output opens every session; the hook falls back to `python3 -m hub` and never fails the session
if `hub` is absent. The hook does not pull the pack: it reports the age of the cached one. A
fresh pack comes from `hub ic pull` in the session or from a scheduled `hub ic pull --scheduled`.

`hub producers list` takes `--db PATH` (an existing store, so run `hub db init` first) plus
root overrides for the three producer data homes (`~/mv-analyst`, `~/week-ahead`,
`~/brief/investing-triage-queue` by default). It is a browse and writes nothing: it reads the
triage cursor to show the queue records not yet consumed, and running it twice prints the same
items. `hub session-open` prints the same producer lines without reading the cursor. Producer
files are never written, moved or truncated.

The stateful producer read is a library function, `hub.producers.consume(conn, scorer=...)`;
`hub sweep` runs it. It owns one transaction: accepted candidates become
findings, the week-ahead beats are recorded in `beat_baseline`, and the triage cursor moves,
all committed together or not at all. An optional `before_commit(conn, result)` hook runs after
those writes, inside the transaction; any exception, including `BaseException` or a deferred
constraint failure at commit, rolls everything back. The sweep uses it to append candidate
outcomes to `sweep_reads`, record coverage findings and its run before the cursor can commit.
After a commit, refused triage candidates are not re-read: the cursor moves past them too, so
callers must treat `ConsumeResult.refused` as needing attention. A beat that merely exists is a
silent baseline: it writes no `beats_proposals` row and the pulse composer never scores it.

Findings (migration 0008): `store.record_finding` is the one writer. A finding's key is
`(kind, subject_key, source_identity)`, where `subject_key` is the source's stable id (a message
id, an axis slug, an episode, a ledger row's date and text) and never a content fingerprint;
writing the same key again updates the row and moves `last_seen_at`. Evidence is a non-empty
JSON object, and `evidence_identity` is the content fingerprint. The lifecycle is `new`,
`queued` (composed into a read, with `queued_evidence_identity` recording the evidence it was
composed with), `read` (only after delivery names the current, queued evidence revision), `raised`
(it became an ask), `settled`, `dismissed` and `expired`. A failed delivery leaves a finding `queued`.
Delivery of an older evidence revision also leaves it queued and eligible for the next read, without
replacing a newer queued revision. A settled, dismissed or expired finding reopens as `new` only
when its evidence identity changes. A write with no key or empty evidence is refused and leaves
no row. The pulse composer selects `new` and `queued` findings with their evidence, and an
empty result says no findings are recorded; it is not an all-clear.

`hub sweep` (`--db PATH`, `--date D` default today in the machine's time zone, `--out-dir DIR`
default `out/sweep`, and the three producer root overrides) is deterministic: no model, no
network. A real run holds the lock it shares with `hub wake`: `data/wake.lock` in the instance
directory (the one the command runs in), whatever `--db` says, because both write the same output
files; a missing `data/` folder is made. While a wake runs it waits up to 60 seconds, then says so
and exits 1. It reads the cached pack (`data/ic`), the
store and the producers' files, and says what it checked before what it found. The coverage
block comes first: the pack (fresh, stale with its age, or missing), the thesis documents (how
many gave views; skipped on purpose, malformed or unavailable, by slug), held symbols with no
view that watches them, views with no visible held or watched item (the pack shows a watchlist
item only when it has a target or entry zones), the pack's limits (twenty firings over seven
days, thirty events over fourteen days, names not comparable), each producer (reached or not,
newest artifact) and IC writes left `unknown`. Each check is `ok`, `limited` or `not-run` with a
reason (a producer with refused candidates is `not-run`: the cursor moved past them). Coverage
is `complete` only when every check ran; any `not-run` check makes it
`incomplete`; a sweep that cannot open the store or write its run record is `failed` and exits 1
(complete and incomplete exit 0). A missing pack is never "nothing held".
Activity (`active` or `quiet`) is set by the read, never by the sweep, and the store refuses
`quiet` beside anything but complete coverage. Titles, view ids and symbols appear only with
`--titles`. A real run consumes the producers, records coverage gaps (an unmapped holding, a
thesis document that gives no view or has malformed views, one that cannot be read, an
`unknown` write) through `store.record_finding` with a low score, stores the run in
`sweep_runs` as `sweep-<date>` with its observations, and candidate outcomes in append-only
`sweep_reads`, all in the consume transaction. A store failure or a crash before commit rolls back
the findings, beats, cursor, reads and run, so a retry reads the same records and refusals. An
unexpected producer
read or hook exception rolls back consume, then records an incomplete run with every producer
`not-run` and its exception reason. If that fallback cannot be recorded, the sweep fails;
process interruptions propagate after rollback without a run record. After commit it writes
`out/sweep/<date>.md` and `<date>.json`; a stopped file write is repaired by a rerun.
A rerun for the same date replaces the run row and files; its comparison baseline stays the
newest earlier run. Candidate outcomes are immutable rows keyed by date, producer, outcome,
reason and content-copy key. Refusal counts come only from these rows, so a same-day source fix
does not erase earlier refusals. Summaries separate earlier refusals from this run's refusals.
Counting measures content multiplicity, not arrivals: each date keeps the highest number of
identical copies seen in a committed read. Queue keys use inbox basename, raw line bytes and
whole-file copy number, not cursor position or inode; other producers use evidence without
its timestamp, source id and copy number. An undetected queue rewrite remains an under-read;
replays add no evidence. The fallback writes only the run row and preserves prior reads.
`--dry-run` merges stored rows with preview outcomes by the same tuple in memory and writes
nothing: no consume, no finding, no run, no file. In the same transaction a real run stores
what the daily read needs (migration 0012): the theme-axis state of each slug on the positions
board, from the board's structured fields and never the truncated summary (`theme_axes` on
the run, keyed by slug), and `read_inputs` on the run (the views, and the fresh pack's held
symbols, events, firings and playbook triggers).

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
time from the same file.

`hub read write` (`--db PATH`, `--date D` default today, `--model M` required, `--dry-run`,
`--out-dir DIR` default `out/reads`) composes at most one page a day from the named run
`sweep-<date>`, never from newer files; a missing run refuses naming `hub sweep`. Design:
`docs/design/daily-read.md`. Findings (source identity `read`, through `store.record_finding`):
thesis changes `theme_vs_thesis` (a theme axis whose position rows changed, on a slug a view's
`Beats:` names) and `status_change_on_thesis` (an alert with a symbol moving to `approaching` or
`triggered_recently` on a symbol a view's `Watching:` names); calendar `event_window` (an event
for a held symbol within `read.event_window_days`, default 7); dashboard upkeep `alert_noise`
(at least `read.alert_noise_count`, default 3, firings of one alert in seven days, a lower
bound) and `nothing_watching` (a playbook trigger `unwatched` or `disarmed`). A change nothing
maps is no finding; trigger and zone changes wait for pack 1.8. The page: coverage first, the
thesis changes (source, prior view, evidence, then two drafted lines), the calendar, upkeep,
and "Would have asked about" (thesis changes only, listed, never sent). `--model` must name a
Claude model (`claude-...`) before anything runs; the drafter is the `claude` command, called
only for thesis-change and calendar findings, and its lines sit between deterministic ones (an
empty or failed answer leaves `(not drafted)`). That call, like every model call in the hub,
goes through `hub/model_call.py`, which runs it with every tool, MCP server, settings file,
hook, plugin and `@`-mention attachment switched off (managed settings still apply), in an
empty temporary directory, with only the environment variables it names (never the IC tokens
or `MASSIVE_API_KEY`), and fails rather than call without a limit. A quiet day with complete
coverage writes no
page, makes no model call and sets the run's `activity` to `quiet`; a page sets `active` and
queues its findings, recording the page's sha256 and its findings in `read_inputs.page` (only a
sent delivery marks them read). A rerun rewrites the same page and queues nothing twice; a sweep
rerun while composing makes it refuse. `--dry-run` writes nothing.

`hub read send` (`--db PATH`, `--date D` default today, `--dry-run`,
`--to-configured-destination`, `--out-dir DIR` default `out/reads`) sends a day's page once through a sender the instance names; the repository ships
none and schedules nothing. The seam is the command in `HUB_READ_SEND_CMD`, else
`read.send_command` in `config.yaml`, run with `--file <path>` and no shell; unset refuses. One
destination is required (`HUB_READ_DESTINATION`, else `read.destination`: one address, no list);
without it the command refuses before anything is frozen or sent. The command sets
`HUB_LETTER_SUBJECT` (`read.subject_label`, default `Daily read`, then `read.subject_tag`,
default `[hub-read]`, then the date: nothing from the read), `HUB_LETTER_RECIPIENT` (the
destination) and `HUB_READ_DELIVERY_ID` (stable per read, so a sender can drop a duplicate: the same id and the same recipient) over
anything inherited, and withholds the IC tokens. To mail the read, point the seam at a script
that mails the file; any other destination (Readwise, for one) is another command on the same
seam, chosen in the instance. The first send freezes the page: only a page whose sha256 is the
one `hub read write` recorded is accepted, its bytes are copied to
`out/reads/frozen/<delivery id>.md`, and a `read_deliveries` row (migration 0013) records the
date, delivery id, sha256, destination, subject and the findings with the evidence identity each
was queued with. Every attempt hands over the frozen bytes, never a page composed again (a page
changed since is noted). A delivery is `pending` (recorded before the hand-off), `sent` (a zero
exit; its findings move from `queued` to `read` in the same transaction), `failed` (a non-zero
exit or a sender that could not start; `hub read send --date D` retries the frozen bytes to the
same destination, and a run for one date never sends another date's read) or `unknown` (a timeout, a signal, an interruption, or found still `pending` by a
later run; never handed over again by any command, and the store refuses it too). A late
non-zero exit cannot make an unknown delivery retryable; only a person's settlement can.
A sent read is a no-op on rerun (exit 0); failed and unknown exit 1; a quiet day exits 0 and
sends nothing.
The sender's exit contract: exit 0 only once the mail is accepted; exit non-zero only when it was
certainly not accepted, because a failed read is handed over again; a sender that cannot tell must
drop a duplicate, which is the same delivery id and the same recipient (`HUB_LETTER_RECIPIENT`):
a read moved to a corrected address keeps its delivery id, so matching on the id alone would drop
it and the hub would record it as sent. A shell wrapper whose mailer is killed exits with a positive code
and so counts as failed.
A failed delivery whose frozen destination is not the configured one is refused, naming
`--to-configured-destination`. With that option the retry goes to the destination configured now:
in the update that claims the retry the row's `destination` changes and the earlier address is
appended to `earlier_destinations` (migration 0014, a JSON array, oldest first, null when never
moved); the bytes, subject and delivery id do not change. It refuses when there is no delivery or
it is pending, sent or unknown, and changes nothing; the store refuses a destination change on any
row that is not failed.
`hub read send settle DATE --sent|--not-sent [--by NAME]` records what a person found for a
pending or unknown delivery (`--sent` also marks its findings read; `--not-sent` makes it failed,
so `hub read send --date DATE` retries it), refuses any other status, `--dry-run` and
`--to-configured-destination`, and sends nothing. `hub read send --dry-run` prints the
destination, subject, delivery id, size and sha256 and writes nothing. It never posts to Discord
and never calls a model. Pointing the seam at a mailer and scheduling the send are operator
steps outside this repository, and the first real send waits until the morning brief's inbox
rule that skips `[hub-read]` mail is live. Design: `docs/design/daily-read.md` "Delivery".

In the evening `hub read write` and `hub read send` look for the UTC date, which is already
tomorrow's, so they need `--date` to find the sweep of the local day.

`hub dry-run count` (`--model M` required, a `claude-...` id; `--date D` default today,
`--periods N` default 3; `--aliases F` default `data/aliases.yaml`; `--week-ahead-root`,
`--mv-analyst-root`) is the first part of the dry run of planned app changes (`hub/dry_run/`,
design: `docs/design/writer-dry-run.md`). It reads every week-ahead ledger row (ended ones too) and
every mv-analyst analysis with its transcript, by the date each states, and prints counts per
source and per 28 days: items, passages proposed, matched, refused by reason, distinct statements
and the source items they come from. It makes one model call per dated item and reads no pack, no
price and no store, writes nothing, and never prints an instrument, a level or a text. Also when
something fails it prints numbers and fixed reasons only. Exit 1 means
a source or an item was not read, so the numbers are too low. The model only points at a passage:
code finds it, matches it against the closed lists in `hub/dry_run/rules.py` and reads instrument,
side and level itself; everything else is refused with one reason from a closed list. Change a
rule only there; raise `RULES_VERSION` when the reading code changes without a list changing. The
alias table is the instance's (a `name`, its `symbol`, and `carries_over`: whether a level quoted
for the name is a level of the symbol); without the file no name carries over.

After updating a checkout, run `hub db migrate` from the instance directory: nothing migrates
on open. The finding writers and `hub pulse write` refuse a store below 0008 with a line naming
`hub db migrate`, `hub sweep` refuses one below 0012 (`--dry-run` reads either) and
`hub read write` refuses one below 0012, `hub read send` (and `settle`) one below 0014 and
`hub wake` one below 0015;
`hub producers list` and `hub session-open` still work on it. Below 0011 a pull still pulls but
skips the IC write check with one line naming `hub db migrate`, and `hub ic writes settle` refuses.

## Repo map

```text
hub/cli.py       argparse entry point; one function per subcommand
hub/importer.py  claude.ai export reader behind `hub import claude-export`
hub/custodian.py custodian CSV reader behind `hub custodian import` (synonym maps, preamble skip)
hub/producers/   read-only producer adapters (mv-analyst index/analyses, week-ahead ledger/beats, triage queue) and `consume`, the stateful read
hub/ic.py        IC adapter: pack read path, the scheduled token's scope check, and the write client (`IcClient.call`, name resolution)
hub/model_call.py the one place a model is started, with no tools (read, pulse and letter)
hub/observations.py per-item pack observations (`pack_generations`, `pack_observations`) and the change rules
hub/ic_writes.py the advisor-action planners, the `ic_writes` log, receipts, revert and settle
hub/ic_visibility.py the check of recent IC writes against a later pack (visible, not yet, mismatch, not checkable)
hub/ic_cli.py    argparse wiring for the `hub ic` write verbs
hub/store.py     SQLite connection, migrations, document revisions, custodian snapshots, backups
hub/sweep.py     `hub sweep`: the coverage checks, the producers' consume, coverage findings, the run record
hub/wake.py      `hub wake`: landings, the quiet wait, the daily run, the lock shared with `hub sweep`
hub/read.py      `hub read write`: the daily read's findings, page, drafter contract and activity
hub/read_send.py `hub read send`: freezing a read, the sender seam, the delivery states, a move of destination and settle
hub/bars.py      daily closes and split events of one symbol for a year, the last completed session, the N-day functions
hub/dry_run/     the dry run of planned app changes: reading rules, passages, shapes, alias table, the proposing call, the count; `price_check.py` holds the nine tests of one level, a pure function; no way to the app
docs/design/     design pages (the daily read, the dry run)
hub/restore.py   backup restore check (integrity, tables, row counts)
hub/migrations/  numbered SQL migrations (NNNN_name.sql), shipped as package data
hub/__main__.py  python -m hub
scripts/check_bars_source.py asks the live bars provider what `hub/bars.py` assumes; run by hand, never by a test
tests/           pytest suite
ROADMAP.md       architecture and phases
.claude/         shared Claude Code settings (hooks only, no secrets)
```

## Architecture in brief

Sources feed a sweep that scores findings deterministically, then drafts a brief only above a
threshold. The operator's answer opens an advisor session seeded with the brief. The hub reads IC
through its API; the session writes changes back itself with `hub ic` verbs.
See `ROADMAP.md` for the diagram. Make every IC change through a `hub ic` verb, never by calling
IC's write API by hand, so it is logged, receipted and revertible.

## Writing to IC

Run `hub ic ...` from the instance directory with `IC_API_TOKEN` in the environment. Each verb
resolves names (never ids) and reads the before-state. It then records a `pending` `ic_writes`
row (`id, at, action, target, method, path, request, before, after, ic_id, receipt_id,
receipt_error, source_ref, reverted_by, status, error`) BEFORE sending, sends the request, reads
the after-state and marks the row `applied`. If IC refuses the request (HTTP below 500) the row
becomes `failed` and nothing changed. If there is no answer (timeout, dropped connection, 5xx) the
row becomes `unknown` with a `WARN`: IC may have applied it, so check IC before retrying. Last it
posts a receipt to IC (`POST /export/handoff-receipts`, `source: investing_hub`). A receipt
failure never undoes the write; it is recorded in `receipt_error` and printed as a `WARN`.
`hub ic writes` shows each row's status.

A receipt records the request, not the result. The later check comes from the pack
(`hub/ic_visibility.py`, migration 0011): after every pull that has a store (`hub ic pull` checks
`--db`, default `data/hub.db`, when it exists at 0011 and otherwise says in one line why it
skipped; `hub ic pull --scheduled` checks after committing its observations), each applied write
from the last 7 days that no later write superseded and no revert undid is marked against the
pack, with the pack generation and the time:
- `visible`: a pack generated after the write shows, for every field the write set that the pack
  carries, the value written. Nothing else marks a write visible.
- `not-visible-yet`: the pack predates the write, or still shows the value from before it.
- `mismatch`: a pack generated after the write shows a value that is neither.
- `not-checkable`: outside what the pack shows: events, trades, lessons, ratios, watchlists,
  deletes and retires, inactive alerts, fields the pack does not carry, a thing missing from the
  pack (an absence never proves a removal), a key two pack rows share, an id that does not parse.
Pack 1.7 is matched by name (alerts and triggers by name, watchlist items by watchlist and
symbol, the keys `hub/observations.py` uses); a pack whose rows carry ids (1.8) is matched by id,
with a watchlist item's logged id read as `watchlist_id:item_id`. Pack 1.7 leaves out watchlist
items with no target or zones, so writes to them are not checkable there. A check against an
older pack never replaces one made against a newer pack. `hub session-open` prints the state
beside each recent write.

A `pending` or `unknown` write is never retried by any command. It stays listed at session open,
however old, until a person checks IC and settles it with `hub ic writes settle ID --applied`
(the row becomes `applied`) or `--not-applied` (it becomes `failed`). Settling changes only the
local log: it records the earlier status, who settled it (`--by`, default the login name) and
when, sends nothing, and refuses any row that is not `pending` or `unknown`. A settled write has
no recorded IC reply, so `hub ic revert` refuses it.

This depends on IC PR #383 being deployed (with #381): it adds `GET /triggers` and
`GET /triggers/{id}` to the advisor token and lets `PUT`/`DELETE /events/{uuid}` through. `--dry-run` prints the resolved
request and sends nothing (it still reads to resolve names). `--source-ref` records provenance.

Name resolution: an alert is matched by exact name, else a unique prefix; a watchlist item by
symbol, plus `--watchlist NAME` when the symbol is on several; an account by name. Zero or several
matches stop with an error listing the candidates. Triggers are found by name through
`GET /triggers` (or by `--id`), with before and after state from `GET /triggers/{id}`. Events are
addressed by `--id` (printed by `event add`): IC's advisor token can read no single event, so event
updates and removals capture no before-state. Fields: `--thesis` replaces, `--append-thesis` appends,
`--clear FIELD` sets a field to null, `--entry-zone tier:low:high` repeats (empty bound = null).

Confirmation policy (enforced in `hub/ic_writes.py`): these need `--yes`. Confirm with Andrew in
chat first, then pass `--yes`.
- `trade log`;
- any write that deactivates or removes an alert (`alert modify --inactive`, `alert remove`, or a
  revert that does either);
- any write that sets, changes or clears a level: every `alert add`, an alert's threshold or
  condition (`alert modify --threshold|--condition`), a watchlist item's `--target-price` or
  `--entry-zone` (or `--clear` of either), or a revert that restores one. Levels and sizes are
  always proposed, never applied silently.

Everything else (notes, theses, names, cooldowns, events, triggers, lessons) applies directly.

`hub ic revert ID` undoes one write and logs the revert. A create is removed where IC has a
delete route (alerts, events); a modify is restored from the recorded before-state (changed
fields only); a removed alert is re-created from its before-state (new id; trigger links are not
restored); a trigger update is restored like any modify. Everything else (trades, watchlist
items and watchlists, ratios, lessons, trigger adds and retires, event edits and removals) is
refused with the reason. Only `applied` writes can be reverted. It also refuses when IC no longer
matches the recorded after-state, or, for events (which the token cannot read), when a later hub
write touched the same event.

The handoff flow is retired. Migration 0007 leaves the old `handoffs` table and its rows alone;
nothing uses it. IC's contract docs still describe handoff blocks as an optional legacy path;
ignore that path.

## Session start and follow-ups

- At session start, state the date and time from the `now:` line of `hub session-open` before
  anything else. Do not guess the date or the weekday.
- When Andrew agrees to a dated action (for example "CCJ GTCs expire Oct 15: check fill, log
  trade"), record it in kitchen-table with the `table` CLI: `table commit add "ACTION" --cue-type
  date --cue-value YYYY-MM-DD --source investing-hub`; use `table followup add` and `table thread
  touch` for follow-ups and the conversation thread. The binary is `$TABLE_BIN` (default
  `table`); if it is absent, say so in one line and carry on.
- Before closing a session, name each thing that was settled in it and is not yet applied, ask
  about the ones that need a yes, apply them with the `hub ic` verbs, and say what stays open.
- The flow is one way. Put the action text and date in kitchen-table, but never let kitchen-table
  read hub or IC data, and do not paste holdings, values or account names into it.

## Database / storage

Local SQLite at `data/hub.db`, schema defined by numbered SQL migrations applied in order and
tracked in a `schema_version` table. Connections use WAL mode with foreign keys on. Add a
schema change as the next `hub/migrations/NNNN_name.sql`; never edit an applied migration.
Back up only with `hub db backup` (the online `.backup` API); a plain file copy can capture the
database mid-write. Backups are `backups/hub-<UTC timestamp>.db`; a copy that fails
`PRAGMA integrity_check` is deleted, the command exits 1 and nothing is pruned.

## Conventions

- Stdlib first; `PyYAML` is the only runtime dependency.
- Every subcommand is its own function so it can be replaced independently.
- Tests use synthetic data only.
- Line length 100, `ruff` defaults plus import sorting.
- Conventional commits.

## Critical gotchas

- The repo is public: never commit holdings, values, account names, real packs or import files.
- `import/`, `data/`, `backups/` and `*.db` are gitignored. Keep it that way.
- Never copy a real context pack into a test fixture.
- Never copy the database file by hand; use the backup command.

## Environment

| Variable | Purpose |
|---|---|
| `IC_API_TOKEN` | IC API token carrying both `pack:read` and `advisor:write` (the pack reads and the `hub ic` write verbs), resolved at call time from a credential manager; never stored in the repo |
| `IC_PACK_TOKEN` | IC API token carrying `pack:read` only, for `hub ic pull --scheduled`. Set it in the scheduled job's environment and nowhere else: not in `.env.local`, not in the session (`hub session-open` warns if it is there). The scheduled pull refuses to run if IC says this token can write, and if `IC_API_TOKEN` is also set |
| `TABLE_BIN` | Optional; the kitchen-table `table` binary used to record follow-ups (default `table`). Absent is fine: skip with a note |
| `HUB_IC_BASE_URL` | Optional; overrides `ic.base_url` from `config.yaml` (see `config.example.yaml`) |
| `HUB_READ_SEND_CMD` | Optional; the sender `hub read send` runs with `--file <frozen page>` (overrides `read.send_command`). With neither set the send refuses; the repository ships no sender |
| `HUB_READ_DESTINATION` | Optional; the one address a read goes to (overrides `read.destination`). One of the two is required |
| `MASSIVE_API_KEY` | Massive market-data key, read by the `massive` MCP server declared in `.mcp.json`, either via `${MASSIVE_API_KEY}` expansion (resolved from `.env.local` at launch) or resolved by the server itself from a gitignored `.env.massive` (README "Resolving the key per server"); never commit it |
| `OP_CONNECT_HOST` | 1Password Connect URL (`http://<connect-host>:8090`); selects the `connect` path of `scripts/hub-session.sh`, which resolves `.env.local` via `~/.claude/scripts/op-resolve.py` and starts `claude` so `MASSIVE_API_KEY` and `IC_API_TOKEN` reach the session |
| `HUB_INSTANCE_DIR` | Optional; the directory `scripts/hub-session.sh` works in and reads `.env.local` from. Unset, it is the current directory, so run the script from the instance directory |
| `HUB_SESSION_MODE` | Optional; `connect`, `op` or `env` forces one credential path in `scripts/hub-session.sh`. Unset, it auto-detects: `env` (both variables already set), then `connect` (`OP_CONNECT_HOST` set), then `op` (the 1Password CLI is installed, resolving `.env.local` with `op run`). `.env.local` is required except in `env` mode |

`.mcp.json` is local-only (gitignored); copy it from `.mcp.json.example`.

Per-machine values (IC base URL, credential references) live in `CLAUDE.local.md` and
`config.yaml` in the instance directory (the one you run `hub` from), not the code checkout, so
personal data stays out of the code tree; see `CLAUDE.local.md.example` for the shape.

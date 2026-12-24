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
hub levels SYMBOL [--titles] [--db PATH]  # facts about one symbol's levels in the cached pack against a year of closes; writes nothing
hub levels --check [--max N] [--db PATH]  # ask the price source about splits and note each level proven to be from before one; at most N requests (40)
hub levels --stale [--titles] [--db PATH]  # the open notes, and the symbols the last check did not check; no network call
hub levels --leave ID [--db PATH]  # close one note: the level stays as it is
hub material SYMBOL [--db PATH] [--mv-analyst-root R] [--week-ahead-root R]  # one page on one symbol: thesis, changes, levels, firings, open calls; private output; writes nothing
hub owed list|add|ask|cannot|done|drop  # what calls for the owner to act and is still open; read docs/owed.md before you run or change it (private output)
hub ic pull [--max-age H] [--db PATH]  # fetch the context pack into data/ic/ (IC_API_TOKEN) and check recent IC writes against it; no-op if the cache is younger than H hours
hub ic pull --scheduled [--max-age H] [--db PATH]  # unattended pull: IC_PACK_TOKEN only, refuses a write-capable token, records observations
hub ic show [--counts]     # counts-only view of the cached context pack
hub session-open           # print the session status block; always exits 0, read-only
hub sweep [--date D] [--dry-run] [--titles]  # coverage first, then findings; out/sweep/<date>.md
hub wake [--dry-run]       # run the sweep when an analysis has landed, and once a day; with digest.mode preview also writes out/digest/<date>.md, sends nothing
hub read write [--date D] --model M [--dry-run]  # at most one read a day from sweep-<date>; out/reads/<date>.md
hub read send [--date D] [--dry-run]  # send out/reads/<date>.md once through the instance's sender (HUB_READ_SEND_CMD)
hub read send --date D --to-configured-destination [--dry-run]  # retry a failed read at the address configured now; refuses any other
hub read send settle DATE --sent|--not-sent [--by NAME]  # record by hand whether a pending or unknown read arrived; sends nothing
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
them from the instance directory (the working directory that holds data/, backups/ and import/).
They exit 1 with one line on stderr on failure. After updating a checkout, run `hub db migrate`
from the instance directory: nothing migrates on open.

`docs/commands.md` covers `hub import claude-export`, `hub doc`, `hub session-open` and the store
version each command needs: read it when you use or change one of them, or when a command refuses
the store.

`docs/pack-pull.md` covers the pack pull and its observation rules: read it before you change the
pull or act on a change it reports. `hub ic pull` calls the live IC API. `hub ic pull --scheduled`
is the pull for an unattended job. It reads its token from `IC_PACK_TOKEN` (a `pack:read`-only
token) and never from `IC_API_TOKEN`; if `IC_API_TOKEN` is set in its environment it refuses. It
prints the stored line and one line of counts (items, changes, unchanged, baselines, rebaselined,
unknown, ambiguous), never names or values.

`docs/custodian-import.md` covers `hub custodian`: read it before you import a custodian file or
change the import.

`docs/producers-and-findings.md` covers the producer read and the findings: read it before you work
on a producer or on anything that writes or uses a finding. Producer files are never written, moved
or truncated.

`docs/sweep-and-wake.md` covers `hub wake` and `hub sweep`: read it before you schedule, change or
interpret either. Titles, view ids and symbols appear only with `--titles`.

`docs/change-digest.md` covers the change digest that `hub wake` makes: read it before you turn it
on, change it or interpret a preview. `digest.mode` is `off` by default, and nothing is sent.

`docs/levels.md` covers `hub levels`: read it before you change it or interpret its output.

`docs/material.md` covers `hub material`: read it before you run it, change it or quote its output.

`docs/read-and-send.md` covers `hub read write` and `hub read send` (design:
`docs/design/daily-read.md`): read it before you run or change either, write a sender, settle a
delivery or touch the drafter's model call. That call, like every model call in the hub, goes
through `hub/model_call.py`, which runs it with every tool, MCP server, settings file, hook, plugin
and `@`-mention attachment switched off (managed settings still apply), in an empty temporary
directory, with only the environment variables it names (never the IC tokens or `MASSIVE_API_KEY`),
and fails rather than call without a limit.

A delivery is `pending` (recorded before the hand-off), `sent` (a zero exit; its findings move from
`queued` to `read` in the same transaction), `failed` (a non-zero exit or a sender that could not
start; `hub read send --date D` retries the frozen bytes to the same destination, and a run for one
date never sends another date's read) or `unknown` (a timeout, a signal, an interruption, or found
still `pending` by a later run; never handed over again by any command, and the store refuses it
too). A late non-zero exit cannot make an unknown delivery retryable; only a person's settlement
can. `hub read send` sets `HUB_LETTER_SUBJECT` (`read.subject_label`, default `Daily read`, then
`read.subject_tag`, default `[hub-read]`, then the date: nothing from the read),
`HUB_LETTER_RECIPIENT` (the destination) and `HUB_READ_DELIVERY_ID` (stable per read, so a sender
can drop a duplicate: the same id and the same recipient) over anything inherited, and withholds
the IC tokens. Pointing the seam at a mailer and scheduling the send are operator steps outside
this repository, and the first real send waits until the morning brief's inbox rule that skips
`[hub-read]` mail is live.

In the evening `hub read write` and `hub read send` look for the UTC date, which is already
tomorrow's, so they need `--date` to find the sweep of the local day.

## Repo map

```text
hub/cli.py       argparse entry point; one function per subcommand
hub/config_file.py reads `config.yaml` for every reader of it; a value that cannot be built is named by its key, never shown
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
hub/digest.py    the change digest inside `hub wake`: taking lines in, the daily decision, the preview
hub/read.py      `hub read write`: the daily read's findings, page, drafter contract and activity
hub/read_send.py `hub read send`: freezing a read, the sender seam, the delivery states, a move of destination and settle
hub/bars.py      daily closes and split events of one symbol for a year, the last completed session, the N-day functions
hub/levels.py    `hub levels`: one symbol's levels in the pack, and facts about each against the closes
hub/material.py  `hub material`: the page on one symbol, put together from the pack, the store and the open calls
hub/dry_run/     a dry run of planned IC changes; `price_check.py` holds the nine tests of one level, a pure function
docs/design/     design pages (the daily read)
docs/*.md        feature pages, each named under Commands or Writing to IC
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

`docs/writing-to-ic.md` covers what a write records and sends, the later check against the pack,
name resolution and revert: read it before you use or change a `hub ic` write verb.

Run `hub ic ...` from the instance directory with `IC_API_TOKEN` in the environment. If there is no
answer (timeout, dropped connection, 5xx) the write's `ic_writes` row becomes `unknown` with a
`WARN`: IC may have applied it, so check IC before retrying.

A `pending` or `unknown` write is never retried by any command. It stays listed at session open,
however old, until a person checks IC and settles it with `hub ic writes settle ID --applied`
(the row becomes `applied`) or `--not-applied` (it becomes `failed`). Settling changes only the
local log: it records the earlier status, who settled it (`--by`, default the login name) and
when, sends nothing, and refuses any row that is not `pending` or `unknown`. A settled write has
no recorded IC reply, so `hub ic revert` refuses it.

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
- When the `owed:` line of `hub session-open` names `hub owed ask`, run it, ask Andrew and record his answer.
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

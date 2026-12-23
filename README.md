# Investing Hub

The advisor and attention layer that pairs with
[Investing Companion](https://github.com/smithadifd/investing_companion) (IC). IC is the system of
record for live market state; the hub keeps the operator's theses, principles and profile, works
out what new information means for that book, and decides when something deserves attention.

This repo is machinery only. Personal data lives in a local SQLite database and gitignored local
files and is never committed. See [ROADMAP.md](ROADMAP.md) for the architecture and phases.

**Status:** early. Every `hub` subcommand in the first milestone is implemented: the store and its backups, the claude.ai import, the IC pack client and the session-open status block.

Released continuously from `main`; there are no versioned releases.

## Quick start

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e .[dev]
hub --help
```

## Commands

| Command | Purpose |
|---|---|
| `hub db init` / `migrate` / `backup` / `restore-check` | Local database lifecycle and backups (`restore-check` defaults to the newest backup) |
| `hub import claude-export` | Import a claude.ai export as document revisions |
| `hub ic pull` / `docs` / `show` | Read the Investing Companion context pack and contract docs; a pull also checks whether the pack shows recent IC writes |
| `hub ic writes` / `writes settle` / `revert` | The log of writes made to Investing Companion with each one's pack state; settle a pending or unknown write by hand (sends nothing); undo one write |
| `scripts/hub-session.sh` | Start Claude Code with `MASSIVE_API_KEY` and `IC_API_TOKEN` resolved from `.env.local` (needs `OP_CONNECT_HOST`) |
| `hub doc list` / `show` / `revise` | List documents, print any revision of one, and append a session revision (`revise` needs `--source-ref`; a new slug needs `--kind`) |
| `hub custodian import` / `list` | Import a custodian positions or transactions CSV as one snapshot (dry run by default; `--apply` writes) and list the snapshots |
| `hub letter midweek` | The weekly letter on the mechanical merit gate (silent unless something clears; `--deliver` hands it to `HUB_LETTER_SEND_CMD`) |
| `hub session-open` | Checks run when an advisor session opens |
| `hub sweep` | Say what was checked (coverage first), then what was found; writes `out/sweep/<date>.md` and a JSON twin (`--dry-run` writes nothing) |
| `hub wake` | Run the sweep when a week-ahead or mv-analyst analysis has landed, and once a day; made for a scheduler to run often (`--dry-run` says what it would do and writes nothing) |
| `hub read write` | At most one read a day, composed from that day's sweep run into `out/reads/<date>.md` (`--model` names the Claude model that drafts; a quiet, fully covered day writes nothing) |
| `hub read send` / `send settle` | Send a day's read once, to one configured destination, through the sender your instance names (`HUB_READ_SEND_CMD`); retry a failed one by its date; settle a delivery whose outcome is unknown (sends nothing) |

### Custodian exports

`hub custodian import` reads CSV exports only; PDF statements are not parsed. Keep the files
under `import/` in your instance directory (the one you run `hub` from), one folder per custodian, date and account:

```text
import/custodians/<custodian>/<YYYY-MM-DD>/<account-label>/positions.csv
import/custodians/<custodian>/<YYYY-MM-DD>/<account-label>/transactions.csv
import/custodians/<custodian>/<YYYY-MM-DD>/<account-label>/statement.pdf
```

The `<account-label>` folder becomes the snapshot's account (pass `--account` to set it by hand),
so `hub custodian list` tells several accounts at one custodian apart.

Run it without `--apply` first to see how the headers map and how many rows were found; pass
`--map "Header As Written=field"` for any column it does not recognise. Overrides are persisted
with the snapshot so `hub custodian list` reuses them when counting data rows.

### Midweek letter

`hub letter midweek` grades the thesis documents in the store against two legs of evidence: the
beats corpus from mv-analyst, and a rotation scan supplied with `--scan-file` (views are parsed
from thesis document bodies; see `hub/letter.py` for the views shape). The scan is a JSON file:

```json
{
  "benchmark": "BAA",
  "asof": "2026-02-09",
  "rows": [
    {"ticker": "BOT", "close": 103.0, "ret20": 3.0, "rs20": -1.0, "pct52w": 40.0}
  ]
}
```

`ticker` and `close` are required in each row; `ret20`, `ret60`, `rs20`, `rs60`, `pct52w`,
`sma200`, `trend`, `crossed` and the row's own `asof` are optional. Without `--scan-file` the
market leg is off — the output says "market leg off: no scan source configured" and only the
corpus leg can clear the gate. A no-scan rerun refuses to replace that date's scan-backed letter
unless `--force` is given. A quiet week prints one status line and writes no file. `--deliver`
hands the written letter to the command in `HUB_LETTER_SEND_CMD` (unset means a clear refusal).
A successful delivery is marked per issue date, so rerunning `--deliver` does not send twice; the
repo itself schedules nothing and sends nothing.

### Sweep

`hub sweep` reads the cached pack, the store and the producers' files (no model, no network)
and starts its output with a coverage block: the pack, the thesis documents, held symbols with no
view, views with no visible held or watched item, the pack's own limits, each producer and IC
writes left `unknown`. Coverage is `complete` only when every check ran, `incomplete` when one
did not (the block says which and why) and `failed` when the sweep itself could not run (exit 1).
A sweep never calls itself quiet: that is the read's call, and only beside complete coverage.
Coverage gaps are recorded as low-score findings. Symbols, view ids and titles stay hidden unless
you pass `--titles`. Run `hub db migrate` first: the sweep needs migration 0012.

### Daily read

`hub read write --model <claude model id>` reads the day's sweep run (run `hub sweep` first) and
writes at most one short page, `out/reads/<date>.md`, only when something changed against a view
you hold, an event is near for a held name, or the coverage was incomplete. A change on a name
or theme no view maps is left to the dashboard. The page starts with what was checked, then
the thesis changes, the calendar, dashboard upkeep, and the shadow asks it would have raised
(listed, never sent). A Claude model drafts two lines per finding; everything else on the page
is deterministic. `--dry-run` prints the page and writes nothing. Settings live under `read:`
in `config.yaml` (see `config.example.yaml`); the design is `docs/design/daily-read.md`.

### Sending the read

`hub read send` hands a day's page to a sender you choose; the repo ships none and schedules
nothing. To mail it, write a small script that mails the file it is given and name it in
`HUB_READ_SEND_CMD` (or `read.send_command` in `config.yaml`). It is run as
`<command> --file <path>`, with no shell, and with `HUB_LETTER_SUBJECT`, `HUB_LETTER_RECIPIENT`
and `HUB_READ_DELIVERY_ID` set by the hub over anything inherited. Set the one destination in
`read.destination` (or `HUB_READ_DESTINATION`): one address, no list; without it nothing is
frozen or sent. The subject is the label, the tag (`[hub-read]` by default) and the date, never
anything from the read. Another destination, such as Readwise, is another command on the same
seam, chosen in your instance.

The exit code is a contract, because a failed read is handed over again:

- Exit 0 only once the mail is accepted.
- Exit non-zero only when the mail was certainly not accepted.
- A sender that cannot tell must drop a duplicate: the same delivery id (`HUB_READ_DELIVERY_ID`)
  and the same recipient (`HUB_LETTER_RECIPIENT`). A read moved to a corrected address keeps its
  delivery id, so matching on the id alone would drop it and the hub would record it as sent.

A shell wrapper whose mailer is killed exits with a positive code (137, say), so the hub counts
that read as failed even if the mail went out. The hub sees a signal, and records unknown, only
when the command it started is the one killed.

A read is sent once. The first send freezes the page (only the page `hub read write` recorded is
accepted), and every retry sends those same bytes. A sender that exits non-zero leaves the read
`failed`; `hub read send --date <date>` retries it. A run for one date never sends another date's
read, so a daily run does not pick up an older failure. A timeout, a signal, or a stop after the
hand-off leaves it `unknown`, and no command sends it again: check your mailbox, then run
`hub read send settle <date> --sent` (its findings are marked read) or `--not-sent` (it becomes
failed, and `hub read send --date <date>` retries it). `hub session-open` lists every delivery
left failed, pending or unknown, with the command for each. `--dry-run` shows the destination,
subject, delivery id, size and sha256 and writes nothing; `settle` refuses it.

A failed read stays bound to the address it was frozen for. After correcting a mistyped address,
run `hub read send --date <date> --to-configured-destination`: it retries that failed read at the
address configured now, with the same bytes, subject and delivery id, and keeps the earlier
address on record. It refuses a read that is not failed. Sending needs migration 0014 (run
`hub db migrate`).

A read carries figures and
goes to you only: before the first real send, make sure anything that summarises your inbox (a
morning brief, say) skips mail tagged `[hub-read]`.

## Onboarding

The [onboarding kit](docs/onboarding/README.md) is a fill-in-the-blanks scaffold for standing up your
own advisor: an interview script, operating instructions and portfolio-state templates.

## Development

```bash
ruff check .
ruff format --check .
pytest
```

## Local configuration

In your instance directory (the one you run `hub` from, not the code checkout), copy
`CLAUDE.local.md.example` to `CLAUDE.local.md` and fill in your persona, credential references
and IC base URL. Keeping it there keeps personal data out of the code tree.

### Massive market-data MCP server

One-time setup:

```bash
brew install uv                  # macOS; the dotfiles Brewfile lists it
uv tool install --with 'mcp<2' "mcp_massive @ git+https://github.com/massive-com/mcp_massive@v0.10.0"
cp .mcp.json.example .mcp.json   # local-only, gitignored
cp .env.example .env.local       # local-only, gitignored; holds 1Password references, not keys
```

The `--with 'mcp<2'` pin is required because mcp_massive 0.10.0 imports `mcp.server.fastmcp`, which mcp 2.x renamed, so an unpinned install dies at start and Claude Code reports `CONNECTION_CLOSED`. If already installed unpinned, re-install with:

```bash
uv tool install --force --with 'mcp<2' "mcp_massive @ git+https://github.com/massive-com/mcp_massive@v0.10.0"
```

Start Claude Code through the launcher. It needs `MASSIVE_API_KEY` (for the `massive` MCP server) and
`IC_API_TOKEN` (for the SessionStart hook) in the session environment, and supports three ways to get them there:

| Path | For | What you do |
|---|---|---|
| `connect` | 1Password Connect users | `export OP_CONNECT_HOST=http://<connect-host>:8090`; `.env.local` holds the `op://` references and `~/.claude/scripts/op-resolve.py` resolves them |
| `op` | 1Password CLI users | Sign in to `op`; `.env.local` holds the same `op://` references and `op run --env-file .env.local` resolves them |
| `env` | Everyone else | Export `MASSIVE_API_KEY` and `IC_API_TOKEN` yourself (by hand or from another secrets manager); no `.env.local` needed |

```bash
# run from the instance directory (the one holding .env.local); extra args pass through
/path/to/hub/scripts/hub-session.sh -p '...'
HUB_INSTANCE_DIR=/path/to/instance /path/to/hub/scripts/hub-session.sh   # or name it explicitly
```

The launcher picks the path itself, in this order: `env` when both variables are already set, then
`connect` when `OP_CONNECT_HOST` is set, then `op` when the `op` CLI is installed. Set
`HUB_SESSION_MODE=connect|op|env` to force one. The launcher works in the current directory (or
`HUB_INSTANCE_DIR`), not the code checkout, and looks for `.env.local` there. It prints `hub-session: using <mode>` to stderr
before it starts `claude`, and exits 2 with a one-line message if no path is available or (for
`connect` and `op`) `.env.local` is missing. Secrets are never printed.

The `connect` path wraps this resolver call:

```bash
OP_CONNECT_HOST=http://<connect-host>:8090 ~/.claude/scripts/op-resolve.py --env-file .env.local -- claude
```

#### Resolving the key per server (no launcher needed)

The default `.mcp.json` passes `${MASSIVE_API_KEY}` through from the shell that started `claude`, so
a plain `claude` in the repo starts the server with an empty key and every call fails with
`Unknown API Key`. To make the server independent of how the session starts, have it resolve its
own key. Put only the Massive reference in `.env.massive` (gitignored by `.env.*`):

```bash
MASSIVE_API_KEY=op://<vault>/<item>/MASSIVE_API_KEY
```

and wrap the server command in your local `.mcp.json`. Use absolute paths, since the file is local:

```json
{
  "mcpServers": {
    "massive": {
      "command": "/Users/<you>/.claude/scripts/op-resolve.py",
      "args": ["--env-file", "/path/to/investing-hub/.env.massive",
               "--", "/Users/<you>/.local/bin/mcp_massive"],
      "env": { "OP_CONNECT_HOST": "http://<connect-host>:8090" }
    }
  }
}
```

For the `op` CLI, use `"command": "op"` with `"args": ["run", "--env-file", "/path/to/investing-hub/.env.massive", "--", "/Users/<you>/.local/bin/mcp_massive"]`
and drop the `env` block. Use a separate env file rather than `.env.local` so the server only receives
its own key, not `IC_API_TOKEN`. If the resolver fails, it exits non-zero before starting the
server, and `/mcp` shows `massive` as failed.
`IC_API_TOKEN` still has to come from the launcher (or the environment); without it,
`hub session-open` prints a `WARN contract:` line.

## License

MIT. See [LICENSE](LICENSE).

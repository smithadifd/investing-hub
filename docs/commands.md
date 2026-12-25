# Command notes

Covers `hub import claude-export`, `hub doc`, `hub session-open` and the store version each command
needs.

`hub import claude-export` reads top-level `*.md` and `knowledge/*.md` (skipping the two IC
contract docs), keys each document by its relative path, and only adds documents not yet stored, so
re-running changes nothing; a file whose content changed is reported, never re-imported. Its
default is a dry run that writes nothing.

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
sender error) for each read delivery left `pending`, `unknown` or `failed`, however old. One
`levels:` line says how many levels are noted as from before a split and how many symbols the last
check did not check (`docs/levels.md`); it holds no symbol and no value. One `owed:` line counts
the items that call for the owner to act (`docs/owed.md`); it holds no name. It never writes
anything and always exits 0. `.claude/settings.json` runs it as the `SessionStart` hook, so its
output opens every session; the hook falls back to `python3 -m hub` and never fails the session
if `hub` is absent. The hook does not pull the pack: it reports the age of the cached one. A
fresh pack comes from `hub ic pull` in the session or from a scheduled `hub ic pull --scheduled`.

The finding writers and `hub pulse write` refuse a store below 0008 with a line naming `hub db
migrate`, `hub sweep` refuses one below 0012 (`--dry-run` reads either) and `hub read write`
refuses one below 0012, `hub read send` (and `settle`) one below 0014 and `hub wake` one below
0015, or below 0016 with `digest.mode: preview`. `hub levels --check`, `--stale` and `--leave`
refuse one below 0017, and every `hub owed` command one below 0018; `hub levels SYMBOL`,
`hub producers list` and `hub session-open` still work on it. Below 0011 a pull still pulls but
skips the IC write check with one line naming `hub db migrate`, and `hub ic writes settle` refuses.

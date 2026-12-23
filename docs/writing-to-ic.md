# Writing to IC

Covers what a `hub ic` write verb records and sends, the later check against the pack, name
resolution and `hub ic revert`. The rules AGENTS.md keeps on it are not repeated here.

Each verb resolves names (never ids) and reads the before-state. It then records a `pending`
`ic_writes` row (`id, at, action, target, method, path, request, before, after, ic_id, receipt_id,
receipt_error, source_ref, reverted_by, status, error`) BEFORE sending, sends the request, reads
the after-state and marks the row `applied`. If IC refuses the request (HTTP below 500) the row
becomes `failed` and nothing changed. Last it posts a receipt to IC (`POST
/export/handoff-receipts`, `source: investing_hub`). A receipt failure never undoes the write; it
is recorded in `receipt_error` and printed as a `WARN`. `hub ic writes` shows each row's status.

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

`hub ic revert ID` undoes one write and logs the revert. A create is removed where IC has a
delete route (alerts, events); a modify is restored from the recorded before-state (changed
fields only); a removed alert is re-created from its before-state (new id; trigger links are not
restored); a trigger update is restored like any modify. Everything else (trades, watchlist
items and watchlists, ratios, lessons, trigger adds and retires, event edits and removals) is
refused with the reason. Only `applied` writes can be reverted. It also refuses when IC no longer
matches the recorded after-state, or, for events (which the token cannot read), when a later hub
write touched the same event.

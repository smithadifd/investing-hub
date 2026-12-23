# The pack pull and its observation rules

Covers what `hub ic pull --scheduled` checks, stores and refuses, `--max-age`, and when a
difference between two packs counts as a change. The rules AGENTS.md keeps on it are not repeated
here.

Before pulling it sends `GET /api/v1/alerts`, a read IC allows only with `advisor:write`, and
continues only on IC's exact missing-scope refusal (HTTP 403 with `detail` `API token lacks the
required scope`). Every other answer stops the run with `refused (<reason>)`: `write-capable` (the
read succeeded), `token-rejected` (401), `forbidden-other` (any other 403), `no-answer` (timeout,
no connection, unreadable reply) or `unexpected-status`. It then needs a successful pack read. It
needs an existing store with migration 0009 (`--db PATH`, default `data/hub.db`). It commits the
generation, content digest and observations before publishing `pack-latest.json` and
`pack-meta.json`. A stopped publication is repaired on retry without recording or reporting changes
again; the cache is only fresh when it agrees with the newest committed generation and its digest.
Publication holds a store writer lock and refuses to overwrite a newer concurrent generation.
Conflicting content with the same `generated_at`, or a pack older than the newest recorded one, is
refused without replacing the cache. History is kept for `pack_pull.history_days` (default 60,
maximum 999999) days back from the newest generation; an oversized setting is refused before
fetching. `--max-age H` (both forms) does nothing when the cached pack, aged from the older of its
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

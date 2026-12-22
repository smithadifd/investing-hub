-- Per-item observation history from the IC context pack (`hub ic pull --scheduled`).
-- One `pack_generations` row per pack, keyed by the pack's own generated time (UTC, fixed
-- width, so it sorts as text); `generated_at` keeps the value as IC sent it. One
-- `pack_observations` row per alert, playbook trigger and watchlist item in that pack.
-- `key_scheme` is 'id' when the pack row carried an id, else 'name'; `item_key` is the key as
-- canonical JSON. A key seen more than once in one pack is stored once with `ambiguous` = 1
-- and no definition or state. `definition` holds what identifies the item beyond its key
-- (symbol, condition, threshold, comparison period; rule and status; target and zones);
-- `state` is the known value as JSON, NULL when unknown; `fields` keeps the observed fields
-- and their freshness stamps. Deleting a generation removes its observations.

CREATE TABLE pack_generations (
    generated_ts   TEXT PRIMARY KEY,
    generated_at   TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    pack_sha256    TEXT NOT NULL,
    recorded_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE pack_observations (
    id           INTEGER PRIMARY KEY,
    generated_ts TEXT NOT NULL REFERENCES pack_generations (generated_ts) ON DELETE CASCADE,
    kind         TEXT NOT NULL CHECK (kind IN ('alert', 'trigger', 'watchlist_item')),
    key_scheme   TEXT NOT NULL CHECK (key_scheme IN ('id', 'name')),
    item_key     TEXT NOT NULL,
    ambiguous    INTEGER NOT NULL DEFAULT 0 CHECK (ambiguous IN (0, 1)),
    definition   TEXT,
    state        TEXT,
    fields       TEXT NOT NULL,
    UNIQUE (generated_ts, kind, key_scheme, item_key)
);

CREATE INDEX pack_observations_key ON pack_observations (kind, key_scheme, item_key);

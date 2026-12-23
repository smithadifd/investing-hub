-- Notes on levels that a split has made stale (`hub levels --check`, `--stale` and `--leave`,
-- `hub/levels_check.py`, `docs/levels.md`). No existing table changes.
--
-- Times are ISO 8601 in UTC with microseconds, so they sort as text.

-- One row per check. The last run is the one with the highest number, also when it had no symbol
-- to ask about.
CREATE TABLE level_check_runs (
    id         INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL
);

-- One row per symbol that a check has covered. A run first writes its number and 'not-asked' on
-- every symbol it covers, so a run that is stopped leaves the rest as not checked. `last_good` is
-- the time of the last good check and does not move for any other result.
CREATE TABLE level_check_symbols (
    symbol     TEXT PRIMARY KEY CHECK (symbol <> ''),
    last_run   INTEGER NOT NULL REFERENCES level_check_runs (id),
    result     TEXT NOT NULL CHECK (result IN ('not-asked', 'not-checked', 'good')),
    reason     TEXT CHECK (reason <> ''),
    last_asked TEXT,
    last_good  TEXT,
    CHECK ((result = 'not-checked') = (reason IS NOT NULL)),
    CHECK (result = 'not-asked' OR last_asked IS NOT NULL),
    CHECK (result <> 'good' OR last_good IS NOT NULL)
);

-- One note: one level, one stored value, one split. `kind`, `key_scheme` and `item_key` are those
-- of `pack_observations`. `level` is canonical JSON: which level of the row, and its value in the
-- form in which the packs are recorded. `stood_since` is the date of the oldest recorded pack that
-- proved it. `pack_ts` is the generated time of the pack the note was made from, and
-- `missing_from` that of the newest pack that no longer holds the row: a mark, not a state.
-- The ratio is not part of the key, so a corrected ratio makes no second note.
CREATE TABLE level_notes (
    id           INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL CHECK (kind IN ('alert', 'watchlist_item')),
    key_scheme   TEXT NOT NULL CHECK (key_scheme IN ('id', 'name')),
    item_key     TEXT NOT NULL,
    level        TEXT NOT NULL CHECK (json_valid(level)),
    split_date   TEXT NOT NULL CHECK (split_date <> ''),
    split_ratio  TEXT NOT NULL CHECK (split_ratio <> ''),
    symbol       TEXT NOT NULL CHECK (symbol <> ''),
    stood_since  TEXT NOT NULL CHECK (stood_since < split_date),
    ratio_remark INTEGER NOT NULL CHECK (ratio_remark IN (0, 1)),
    pack_ts      TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    missing_from TEXT,
    state        TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'ended', 'left')),
    closed_at    TEXT,
    left_by      TEXT,
    UNIQUE (kind, key_scheme, item_key, level, split_date),
    CHECK ((state = 'open') = (closed_at IS NULL)),
    CHECK ((state = 'left') = (left_by IS NOT NULL))
);

-- A note that has ended or was left is final.
CREATE TRIGGER level_notes_state_grammar
BEFORE UPDATE OF state ON level_notes
WHEN NEW.state <> OLD.state AND OLD.state <> 'open'
BEGIN
    SELECT RAISE(ABORT, 'level note: only an open note changes its state');
END;

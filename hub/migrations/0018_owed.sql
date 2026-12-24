-- What calls for the owner to act and is still open (`hub owed`, `hub/owed.py`, `docs/owed.md`).
-- No existing table changes.
--
-- Times are ISO 8601 in UTC with microseconds, so they sort as text. `ask_on` and `last_asked_on`
-- are local dates.

-- One row is one call to act on a playbook trigger or an alert. `kind`, `key_scheme`, `item_key`
-- and `definition` are those of `pack_observations`. `name` is NULL when a trigger is recorded by
-- its id and no cached pack gave its name. `pack_ts` is the generated time of the pack the row was
-- made from; only a newer pack can end it. `asks` counts the asks since the last answer or the
-- last new hit. `cannot_reason` is the owner's own text.
CREATE TABLE owed_items (
    id            INTEGER PRIMARY KEY,
    kind          TEXT NOT NULL CHECK (kind IN ('trigger', 'alert')),
    key_scheme    TEXT NOT NULL CHECK (key_scheme IN ('id', 'name')),
    item_key      TEXT NOT NULL CHECK (item_key <> ''),
    definition    TEXT NOT NULL CHECK (json_valid(definition)),
    name          TEXT CHECK (name <> ''),
    pack_ts       TEXT NOT NULL,
    opened_at     TEXT NOT NULL,
    ask_on        TEXT NOT NULL CHECK (ask_on IS date(ask_on)),
    asks          INTEGER NOT NULL DEFAULT 0 CHECK (asks >= 0),
    last_asked_on TEXT CHECK (last_asked_on IS date(last_asked_on)),
    cannot_at     TEXT,
    cannot_reason TEXT CHECK (cannot_reason <> ''),
    state         TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'ended')),
    outcome       TEXT CHECK (outcome IN ('done', 'changed', 'dropped')),
    ended_at      TEXT,
    ended_by      TEXT CHECK (ended_by = 'owner' OR ended_by GLOB 'pack:?*'
                              OR ended_by GLOB 'write:?*'),
    CHECK (cannot_reason IS NULL OR cannot_at IS NOT NULL),
    CHECK ((state = 'ended') = (outcome IS NOT NULL)),
    CHECK ((state = 'ended') = (ended_at IS NOT NULL)),
    CHECK ((state = 'ended') = (ended_by IS NOT NULL))
);

-- One trigger or alert has at most one open item.
CREATE UNIQUE INDEX owed_items_one_open ON owed_items (kind, key_scheme, item_key)
WHERE state = 'open';

-- An item starts open, ends once, and is final after that.
CREATE TRIGGER owed_items_start_open
BEFORE INSERT ON owed_items
WHEN NEW.state <> 'open'
BEGIN
    SELECT RAISE(ABORT, 'owed item: a new item is open');
END;

CREATE TRIGGER owed_items_final
BEFORE UPDATE ON owed_items
WHEN OLD.state <> 'open'
BEGIN
    SELECT RAISE(ABORT, 'owed item: an ended item does not change');
END;

-- The last known signal of each playbook trigger in the packs read so far. It is kept here because
-- the recorded packs are deleted after a while (`history_days`); no row: no known signal yet.
CREATE TABLE owed_signals (
    key_scheme TEXT NOT NULL CHECK (key_scheme IN ('id', 'name')),
    item_key   TEXT NOT NULL CHECK (item_key <> ''),
    signal     TEXT NOT NULL CHECK (signal <> ''),
    PRIMARY KEY (key_scheme, item_key)
);

-- The last recorded pack that was read. No row: none has been read yet.
CREATE TABLE owed_cursor (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    pack_ts TEXT NOT NULL
);

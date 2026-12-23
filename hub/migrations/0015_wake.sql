-- What `hub wake` has seen and done (`hub/wake.py`). No existing table changes.
--
-- Times are ISO 8601 with their offset and are compared as instants. No column holds text from a
-- source: `item` is a marker name that fits the source's pattern, `reason` and `note` are the
-- hub's own words.

-- When each source started. Markers there at that moment are stored as `baseline`.
CREATE TABLE wake_starts (
    source     TEXT PRIMARY KEY CHECK (source <> ''),
    started_at TEXT NOT NULL
);

-- One row per landing: a marker name and its exact content. A redone analysis writes another
-- content and so is another landing; a marker that goes back to a content stored here is that
-- landing again. `landed_at` is the time the marker states, or, with
-- `landed_estimated` 1, the time the hub first saw it. `marker_gone_at` is when a wake first
-- found a due landing's marker taken away; null while it is there.
CREATE TABLE source_landings (
    id               INTEGER PRIMARY KEY,
    source           TEXT NOT NULL CHECK (source <> ''),
    item             TEXT NOT NULL CHECK (item <> ''),
    sha256           TEXT NOT NULL CHECK (length(sha256) = 64),
    landed_at        TEXT NOT NULL,
    landed_estimated INTEGER NOT NULL CHECK (landed_estimated IN (0, 1)),
    first_seen_at    TEXT NOT NULL,
    marker_gone_at   TEXT,
    note             TEXT,
    UNIQUE (source, item, sha256)
);

-- One row per step and what it is for: a landing, a daily run (local date), or a marker folder
-- that could not be read (source and local date). `unquiet_at` is when its one attempt without
-- quiet started, stored before that attempt. `alerted_on` is the local date of the last failure.
CREATE TABLE wake_steps (
    id              INTEGER PRIMARY KEY,
    step            TEXT NOT NULL CHECK (step <> ''),
    kind            TEXT NOT NULL CHECK (kind IN ('landing', 'daily', 'folder')),
    landing_id      INTEGER REFERENCES source_landings (id),
    source          TEXT,
    local_date      TEXT,
    status          TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_attempt_at TEXT,
    unquiet_at      TEXT,
    done_at         TEXT,
    alerted_on      TEXT,
    reason          TEXT,
    sweep_name      TEXT,
    CHECK (
        (kind = 'landing' AND landing_id IS NOT NULL AND source IS NULL AND local_date IS NULL
            AND status IN ('baseline', 'open', 'done', 'failed', 'superseded'))
        OR (kind = 'daily' AND landing_id IS NULL AND source IS NULL AND local_date IS NOT NULL
            AND status IN ('open', 'done', 'failed', 'lapsed'))
        OR (kind = 'folder' AND landing_id IS NULL AND source IS NOT NULL
            AND local_date IS NOT NULL AND status IN ('done', 'failed'))
    ),
    CHECK ((status = 'done') = (done_at IS NOT NULL)),
    CHECK (status <> 'failed' OR reason IS NOT NULL)
);

CREATE UNIQUE INDEX wake_steps_landing ON wake_steps (step, landing_id) WHERE kind = 'landing';
CREATE UNIQUE INDEX wake_steps_daily ON wake_steps (step, local_date) WHERE kind = 'daily';
CREATE UNIQUE INDEX wake_steps_folder ON wake_steps (step, source, local_date)
    WHERE kind = 'folder';

-- `baseline`, `done`, `superseded` and `lapsed` are final, and nothing goes back to `open` or
-- becomes `baseline`. Two exceptions: a marker folder that came back and is gone again on the same
-- date (`done` to `failed`), and a landing whose marker goes back to its content (`superseded`,
-- which only a landing can be, to `open`).
CREATE TRIGGER wake_steps_status_grammar
BEFORE UPDATE OF status ON wake_steps
WHEN NEW.status <> OLD.status
 AND NOT (OLD.kind = 'folder' AND NEW.status = 'failed')
 AND NOT (OLD.status = 'superseded' AND NEW.status = 'open')
 AND (OLD.status IN ('baseline', 'done', 'superseded', 'lapsed')
      OR NEW.status IN ('baseline', 'open'))
BEGIN
    SELECT RAISE(ABORT, 'wake step: this change of status is not allowed');
END;

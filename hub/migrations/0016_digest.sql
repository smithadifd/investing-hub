-- The change digest (`hub/digest.py`, `docs/change-digest.md`). No existing table changes, and
-- nothing is written here while `digest.mode` is off.
--
-- Times are ISO 8601 in UTC with microseconds, so they sort as text. `local_date` is the date of
-- the machine's time zone, as in `wake_steps`.

-- What each source looked like at the last intake: the next intake compares with it. `revision`
-- grows by one at each intake and names the baseline in the evidence of a line.
CREATE TABLE digest_baseline (
    source   TEXT PRIMARY KEY CHECK (source <> ''),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    state    TEXT NOT NULL CHECK (json_valid(state)),
    taken_at TEXT NOT NULL
);

-- One decision for each local date, "nothing to say" included. An `email` holds its exact text
-- and its state. This version writes only `preview`, which is never sent; the other states are
-- those a sender would need. `retries` is the failed email a `retry` tries again.
-- `file_alerted_on` is the last local date on which the preview's file could not be written.
CREATE TABLE digest_decisions (
    id              INTEGER PRIMARY KEY,
    local_date      TEXT NOT NULL UNIQUE CHECK (local_date <> ''),
    decided_at      TEXT NOT NULL,
    mode            TEXT NOT NULL CHECK (mode <> ''),
    outcome         TEXT NOT NULL
                    CHECK (outcome IN ('nothing', 'capped', 'retry', 'email', 'not-yet')),
    retries         INTEGER REFERENCES digest_decisions (id),
    email_state     TEXT CHECK (email_state IN
                    ('preview', 'pending', 'sent', 'failed', 'unknown', 'retired')),
    email_at        TEXT,
    text            TEXT,
    file_alerted_on TEXT,
    CHECK ((outcome = 'retry') = (retries IS NOT NULL)),
    CHECK ((outcome = 'email') = (email_state IS NOT NULL)),
    CHECK ((outcome = 'email') = (email_at IS NOT NULL)),
    CHECK ((outcome = 'email') = (text IS NOT NULL))
);

-- One row is one line that may go out: part 1 (changed in the app), 2 (needs the owner) or
-- 3 (worth knowing). Its key is the thing (`topic`) and what changed (`evidence_key`, a hash of
-- the part of the evidence that identifies the change). `shown_in` is the preview that showed it:
-- a mark beside the state, because a preview sends nothing.
CREATE TABLE digest_items (
    id           INTEGER PRIMARY KEY,
    part         INTEGER NOT NULL CHECK (part IN (1, 2, 3)),
    topic        TEXT NOT NULL CHECK (topic <> ''),
    evidence_key TEXT NOT NULL CHECK (evidence_key <> ''),
    evidence     TEXT NOT NULL CHECK (json_valid(evidence)),
    source       TEXT NOT NULL CHECK (source <> ''),
    text         TEXT NOT NULL CHECK (text <> ''),
    taken_in_at  TEXT NOT NULL,
    state        TEXT NOT NULL DEFAULT 'waiting'
                 CHECK (state IN ('waiting', 'held', 'sent', 'dropped')),
    reason       TEXT,
    shown_in     INTEGER REFERENCES digest_decisions (id),
    UNIQUE (topic, evidence_key),
    CHECK ((state = 'dropped') = (reason IS NOT NULL))
);

CREATE INDEX digest_items_state ON digest_items (state);

-- A line that was sent or dropped is final, and only a held line (in an email) can be sent.
CREATE TRIGGER digest_items_state_grammar
BEFORE UPDATE OF state ON digest_items
WHEN NEW.state <> OLD.state
 AND (OLD.state IN ('sent', 'dropped') OR (NEW.state = 'sent' AND OLD.state <> 'held'))
BEGIN
    SELECT RAISE(ABORT, 'digest line: this change of state is not allowed');
END;

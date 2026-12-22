-- Delivery of the daily read (`hub read send`, `hub/read_send.py`): one row per read date.
--
-- The first send of a date freezes the page: `frozen_path` holds a copy of its bytes, `sha256`
-- and `byte_count` describe them, and every attempt hands over that file, never a page composed
-- again. `delivery_id` is stable for those bytes and is passed to the sender so it can drop a
-- duplicate. `destination` is the one configured destination and `subject` the label, tag and
-- date. `findings` is a JSON array of the page's findings: `id`, `kind`, `subject_key` and the
-- `evidence_identity` each was queued with; `findings_moved` counts those moved to `read`.
--
-- `status` is exactly one of: 'pending' (recorded before the hand-off), 'sent' (the sender
-- exited zero, or a person settled it as sent), 'failed' (the sender refused or could not start,
-- or a person settled it as not sent; the only status handed over again) and 'unknown' (a
-- timeout, a signal, an interruption, or found still pending by a later run; never handed over
-- again). `attempts` counts hand-offs. `settled_from`, `settled_by` and `settled_at` record the
-- last time a person settled a pending or unknown delivery; settling sends nothing.
--
-- The trigger keeps the grammar in the store too: only a failed delivery becomes pending again,
-- and a sent delivery never changes status.

CREATE TABLE read_deliveries (
    id             INTEGER PRIMARY KEY,
    read_date      TEXT NOT NULL UNIQUE,
    delivery_id    TEXT NOT NULL UNIQUE,
    sha256         TEXT NOT NULL CHECK (length(sha256) = 64),
    byte_count     INTEGER NOT NULL CHECK (byte_count > 0),
    frozen_path    TEXT NOT NULL CHECK (frozen_path <> ''),
    destination    TEXT NOT NULL CHECK (destination <> ''),
    subject        TEXT NOT NULL CHECK (subject <> ''),
    findings       TEXT NOT NULL
                   CHECK (json_valid(findings) AND json_type(findings) = 'array'),
    status         TEXT NOT NULL CHECK (status IN ('pending', 'sent', 'failed', 'unknown')),
    attempts       INTEGER NOT NULL CHECK (attempts >= 1),
    frozen_at      TEXT NOT NULL,
    attempted_at   TEXT,
    finished_at    TEXT,
    sent_at        TEXT,
    error          TEXT,
    findings_moved INTEGER,
    settled_from   TEXT CHECK (settled_from IS NULL OR settled_from IN ('pending', 'unknown')),
    settled_by     TEXT,
    settled_at     TEXT,
    CHECK (status <> 'sent' OR sent_at IS NOT NULL)
);

CREATE TRIGGER read_deliveries_status_grammar
BEFORE UPDATE OF status ON read_deliveries
WHEN (NEW.status = 'pending' AND OLD.status <> 'failed')
  OR (OLD.status = 'sent' AND NEW.status <> 'sent')
BEGIN
    SELECT RAISE(ABORT, 'read delivery: only a failed delivery is handed over again, and a sent one stays sent');
END;

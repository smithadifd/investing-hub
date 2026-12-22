-- Findings get an identity, evidence and a lifecycle; producer beats become a silent baseline.
--
-- Identity: one row per (kind, subject_key, source_identity). subject_key is the producer's
-- stable source id for the thing (a message id, an axis slug, an episode), never a content
-- fingerprint; the fingerprint is evidence_identity, and only a change in it reopens a settled
-- or dismissed finding.
--
-- Lifecycle: new, queued (composed into a read; queued_evidence_identity records the exact
-- evidence it was composed with), read (only after delivery), raised (it became an ask),
-- settled, dismissed, expired.
--
-- Rows written before this migration (no code wrote any) are kept: their subject becomes the
-- subject key and 'legacy:<id>' the source identity. A legacy row stays 'new' only when it was
-- 'new' or 'pending' and carries non-empty evidence; an in-vocabulary closed or surfaced status
-- is kept; anything else becomes 'expired', so the composer never selects it.

ALTER TABLE findings ADD COLUMN subject_key TEXT;
ALTER TABLE findings ADD COLUMN source_identity TEXT;
ALTER TABLE findings ADD COLUMN evidence_identity TEXT;
ALTER TABLE findings ADD COLUMN queued_evidence_identity TEXT;
ALTER TABLE findings ADD COLUMN deadline TEXT;
ALTER TABLE findings ADD COLUMN theme TEXT;
ALTER TABLE findings ADD COLUMN first_seen_at TEXT;
ALTER TABLE findings ADD COLUMN last_seen_at TEXT;
ALTER TABLE findings ADD COLUMN status_changed_at TEXT;

UPDATE findings SET
    subject_key = subject,
    source_identity = 'legacy:' || id,
    evidence_identity = 'legacy',
    first_seen_at = created_at,
    last_seen_at = created_at,
    status_changed_at = created_at,
    status = CASE
        WHEN status IN ('new', 'pending')
             AND json_valid(evidence)
             AND json_type(evidence) = 'object'
             AND (SELECT count(*) FROM json_each(findings.evidence)) > 0
            THEN 'new'
        WHEN status IN ('read', 'raised', 'settled', 'dismissed') THEN status
        ELSE 'expired'
    END;

CREATE UNIQUE INDEX findings_key ON findings (kind, subject_key, source_identity);

-- The store function (hub.store.record_finding) refuses these first, by name; the triggers stop
-- any other writer from storing a row the lifecycle grammar does not allow.
CREATE TRIGGER findings_guard_insert BEFORE INSERT ON findings
BEGIN
    SELECT RAISE(ABORT, 'finding refused: unknown status')
    WHERE NEW.status NOT IN
        ('new', 'queued', 'read', 'raised', 'settled', 'dismissed', 'expired');
    SELECT RAISE(ABORT, 'finding refused: incomplete key')
    WHERE coalesce(trim(NEW.kind), '') = ''
       OR coalesce(trim(NEW.subject_key), '') = ''
       OR coalesce(trim(NEW.source_identity), '') = '';
    SELECT RAISE(ABORT, 'finding refused: empty evidence')
    WHERE CASE
        WHEN json_valid(NEW.evidence) AND json_type(NEW.evidence) = 'object'
            THEN (SELECT count(*) FROM json_each(NEW.evidence))
        ELSE 0
    END = 0;
    SELECT RAISE(ABORT, 'finding refused: empty evidence identity')
    WHERE coalesce(trim(NEW.evidence_identity), '') = '';
    SELECT RAISE(ABORT, 'finding refused: deadline not an ISO date')
    WHERE NEW.deadline IS NOT NULL
      AND (NEW.deadline NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
           OR date(NEW.deadline) IS NOT NEW.deadline);
END;

CREATE TRIGGER findings_guard_status BEFORE UPDATE OF status ON findings
BEGIN
    SELECT RAISE(ABORT, 'finding refused: unknown status')
    WHERE NEW.status NOT IN
        ('new', 'queued', 'read', 'raised', 'settled', 'dismissed', 'expired');
END;

CREATE TRIGGER findings_guard_update
BEFORE UPDATE OF kind, subject_key, source_identity, evidence, evidence_identity, deadline
ON findings
BEGIN
    SELECT RAISE(ABORT, 'finding refused: incomplete key')
    WHERE coalesce(trim(NEW.kind), '') = ''
       OR coalesce(trim(NEW.subject_key), '') = ''
       OR coalesce(trim(NEW.source_identity), '') = '';
    SELECT RAISE(ABORT, 'finding refused: empty evidence')
    WHERE CASE
        WHEN json_valid(NEW.evidence) AND json_type(NEW.evidence) = 'object'
            THEN (SELECT count(*) FROM json_each(NEW.evidence))
        ELSE 0
    END = 0;
    SELECT RAISE(ABORT, 'finding refused: empty evidence identity')
    WHERE coalesce(trim(NEW.evidence_identity), '') = '';
    SELECT RAISE(ABORT, 'finding refused: deadline not an ISO date')
    WHERE NEW.deadline IS NOT NULL
      AND (NEW.deadline NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
           OR date(NEW.deadline) IS NOT NEW.deadline);
END;

-- Beats the producer already has: recorded once, silently. A beat that merely exists is not a
-- proposal and never reaches the composer.
CREATE TABLE beat_baseline (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL CHECK (trim(name) <> ''),
    weight        TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    UNIQUE (name, weight)
);

-- Proposal rows written before this migration came from beats that merely existed: they move
-- into the baseline and are retired from the proposal queue (kept, with status 'baseline').
INSERT OR IGNORE INTO beat_baseline (name, weight, first_seen_at, last_seen_at)
SELECT proposal, coalesce(rationale, ''), created_at, created_at
FROM beats_proposals
WHERE status = 'proposed' AND trim(proposal) <> '';

UPDATE beats_proposals SET status = 'baseline' WHERE status = 'proposed';

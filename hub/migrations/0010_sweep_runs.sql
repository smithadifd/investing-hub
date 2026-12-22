-- One row per sweep date (`hub sweep`): a named generation, `sweep-<date>`, holding what the sweep
-- checked (its coverage and checks as JSON) and the pack observations it used. Append-only
-- sweep_reads holds candidate outcomes. A rerun replaces the run row's content (`runs`
-- counts the runs) and clears `activity`, which only the read sets. A run's comparison baseline
-- is the newest row with an earlier date, so neither a rerun nor a dry run (which writes no
-- row) moves it.
--
-- `coverage` is `complete` or `incomplete`: a failed sweep writes no row. `activity` is NULL
-- until the read sets it, and `quiet` is refused beside anything but complete coverage.

CREATE TABLE sweep_runs (
    id              INTEGER PRIMARY KEY,
    name            TEXT NOT NULL UNIQUE,
    sweep_date      TEXT NOT NULL UNIQUE
                    CHECK (sweep_date GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                           AND date(sweep_date) IS sweep_date),
    coverage        TEXT NOT NULL CHECK (coverage IN ('complete', 'incomplete')),
    activity        TEXT CHECK (activity IS NULL OR activity IN ('active', 'quiet')),
    checks          TEXT NOT NULL CHECK (json_valid(checks)),
    observations    TEXT NOT NULL CHECK (json_valid(observations)),
    evidence        TEXT NOT NULL CHECK (json_valid(evidence)),
    baseline_name   TEXT,
    pack_generation TEXT,
    first_run_at    TEXT NOT NULL,
    last_run_at     TEXT NOT NULL,
    runs            INTEGER NOT NULL DEFAULT 1 CHECK (runs >= 1),
    CHECK (name = 'sweep-' || sweep_date),
    CHECK (activity IS NOT 'quiet' OR coverage = 'complete')
);

-- Content multiplicity, not arrivals: a date retains every outcome/reason/content-copy tuple.
-- WITHOUT ROWID prevents REPLACE from deleting a different tuple through a rowid collision.
CREATE TABLE sweep_reads (
    sweep_date      TEXT NOT NULL REFERENCES sweep_runs(sweep_date)
                    DEFERRABLE INITIALLY DEFERRED,
    producer        TEXT NOT NULL CHECK (producer IN ('mv-analyst', 'week-ahead', 'triage-queue')),
    kind            TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN ('recorded', 'refused')),
    reason          TEXT NOT NULL,
    record_key      TEXT NOT NULL
                    CHECK (length(record_key) = 64 AND record_key NOT GLOB '*[^0-9a-f]*'),
    source_id       TEXT NOT NULL,
    evidence_identity TEXT NOT NULL,
    line            TEXT NOT NULL,
    first_run_at    TEXT NOT NULL,
    PRIMARY KEY (sweep_date, producer, outcome, reason, record_key),
    CHECK ((outcome = 'recorded' AND reason = '') OR
           (outcome = 'refused' AND length(trim(reason)) > 0 AND length(trim(line)) > 0))
) WITHOUT ROWID;

CREATE TRIGGER sweep_reads_insert_only BEFORE INSERT ON sweep_reads
WHEN EXISTS (
    SELECT 1 FROM sweep_reads
    WHERE sweep_date = NEW.sweep_date AND producer = NEW.producer
      AND outcome = NEW.outcome AND reason = NEW.reason AND record_key = NEW.record_key
)
BEGIN
    SELECT RAISE(ABORT, 'sweep read already recorded');
END;

CREATE TRIGGER sweep_reads_no_update BEFORE UPDATE ON sweep_reads
BEGIN
    SELECT RAISE(ABORT, 'sweep reads are append-only');
END;

CREATE TRIGGER sweep_reads_no_delete BEFORE DELETE ON sweep_reads
BEGIN
    SELECT RAISE(ABORT, 'sweep reads are append-only');
END;

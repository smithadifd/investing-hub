-- One row per sweep date (`hub sweep`): a named generation, `sweep-<date>`, holding what the sweep
-- checked (its coverage and checks as JSON), the pack observations it used and the candidate
-- evidence it read. A rerun for the same date replaces the row's content in place (`runs`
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

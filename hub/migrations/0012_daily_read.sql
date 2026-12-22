-- The daily read (`hub read write`) is composed from one named sweep run, never from files that
-- changed later. The sweep stores what the read needs on its run row, in the same transaction.
--
-- `theme_axes`: the theme axes the mv-analyst positions board showed in that run, as a JSON
-- object keyed by the axis slug. Each value holds the structured board content (`state`: the
-- axis title and its position rows, each guest, position, since and episode), the producer's
-- fingerprint of the block (`identity`), `as_of` and `source_path`; never the producer's
-- truncated summary. A slug that occurs twice on one board is left out. NULL when the run did
-- not read mv-analyst. A rerun for the same date replaces it.
--
-- `read_inputs`: the thesis views the run read (id, title, weight, watching, beats, claim) and,
-- only when the run's pack was fresh, the pack rows the read uses: held symbols, upcoming events,
-- recent alert firings and playbook triggers.
--
-- Both are NULL for a run recorded before this migration; the read refuses such a run and names
-- `hub sweep`.

ALTER TABLE sweep_runs ADD COLUMN theme_axes TEXT
    CHECK (theme_axes IS NULL OR (json_valid(theme_axes) AND json_type(theme_axes) = 'object'));

ALTER TABLE sweep_runs ADD COLUMN read_inputs TEXT
    CHECK (read_inputs IS NULL OR json_valid(read_inputs));

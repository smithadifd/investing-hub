-- Whether IC still shows what the hub wrote (`hub/ic_visibility.py`), and writes a person
-- settled by hand (`hub ic writes settle`).
--
-- `visibility` is set after a pull for recent applied writes: 'visible' (a pack generated after
-- the write shows every written field the pack carries), 'not-visible-yet' (the pack predates
-- the write, or still shows the earlier value), 'mismatch' (a later pack shows another value) or
-- 'not-checkable' (outside what the pack shows). NULL means not checked. `visibility_detail`
-- says why in a few words (field names only, never values); `visibility_generated` is the pack
-- generation it was checked against (sortable UTC text, as in `pack_generations`), and
-- `visibility_checked_at` when.
--
-- `settled_from` is the status a pending or unknown write had when a person settled it ('applied'
-- or 'failed' is then its status); `settled_by` and `settled_at` record who and when. Settling
-- changes only this log: nothing is sent to IC.

ALTER TABLE ic_writes ADD COLUMN visibility TEXT
    CHECK (visibility IS NULL
           OR visibility IN ('visible', 'not-visible-yet', 'mismatch', 'not-checkable'));
ALTER TABLE ic_writes ADD COLUMN visibility_detail TEXT;
ALTER TABLE ic_writes ADD COLUMN visibility_generated TEXT;
ALTER TABLE ic_writes ADD COLUMN visibility_checked_at TEXT;
ALTER TABLE ic_writes ADD COLUMN settled_from TEXT
    CHECK (settled_from IS NULL OR settled_from IN ('pending', 'unknown'));
ALTER TABLE ic_writes ADD COLUMN settled_by TEXT;
ALTER TABLE ic_writes ADD COLUMN settled_at TEXT;

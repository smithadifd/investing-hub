-- Moving a failed delivery of the daily read to the destination configured now
-- (`hub read send --date DATE --to-configured-destination`).
--
-- `earlier_destinations` is a JSON array of the addresses the delivery was moved from, oldest
-- first; NULL when it never moved. The move happens in the update that claims the retry (failed
-- to pending); the frozen bytes, the subject and the delivery id do not change.
--
-- The trigger keeps the rule in the store too: only a failed delivery changes destination.

ALTER TABLE read_deliveries ADD COLUMN earlier_destinations TEXT
    CHECK (earlier_destinations IS NULL
           OR (json_valid(earlier_destinations) AND json_type(earlier_destinations) = 'array'));

CREATE TRIGGER read_deliveries_destination_grammar
BEFORE UPDATE OF destination ON read_deliveries
WHEN NEW.destination <> OLD.destination AND OLD.status <> 'failed'
BEGIN
    SELECT RAISE(ABORT, 'read delivery: only a failed delivery changes destination');
END;

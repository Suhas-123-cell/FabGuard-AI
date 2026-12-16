BEGIN;

-- A delivery that was released (contended incident, infrastructure error) or failed is not
-- claimable before this time, so it does not spin or hide younger deliveries behind it.
ALTER TABLE event_deliveries
    ADD COLUMN IF NOT EXISTS available_at timestamptz;

COMMIT;

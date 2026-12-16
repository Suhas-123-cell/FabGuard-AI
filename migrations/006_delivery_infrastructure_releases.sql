BEGIN;

-- How many times a delivery was handed back because of an infrastructure failure (provider
-- outage or rejected credentials, lost database connection). Those releases do not spend an
-- attempt, so this counter is what ends a delivery that can never succeed.
ALTER TABLE event_deliveries
    ADD COLUMN IF NOT EXISTS infrastructure_releases integer NOT NULL DEFAULT 0;

COMMIT;

"""Init-container helper: block until PostgreSQL is usable, so pods do not crash-loop on start.

Without --schema it waits for a connection. With --schema it also waits until the `fabguard-init`
Job has finished, detected by the reference corpus being indexed (that is the Job's last step) and
by the newest migration's column being present, so a database that still has an older schema (and
an old index) is not taken for a migrated one.
Reads FABGUARD_DATABASE_URL and uses only psycopg, which the application image already ships.
"""

import argparse
import os
import sys
import time

import psycopg

SCHEMA_READY = (
    "SELECT to_regclass('public.event_deliveries') IS NOT NULL"
    " AND to_regclass('public.reference_passages') IS NOT NULL"
    " AND EXISTS (SELECT 1 FROM reference_passages)"
    # migrations/006_delivery_infrastructure_releases.sql: the worker's queries need this column.
    " AND EXISTS (SELECT 1 FROM pg_attribute"
    " WHERE attrelid = to_regclass('public.event_deliveries')"
    " AND attname = 'infrastructure_releases' AND NOT attisdropped)"
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", action="store_true", help="also wait for migrations and index")
    parser.add_argument("--timeout", type=float, default=600.0)
    args = parser.parse_args()
    url = os.environ["FABGUARD_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
    deadline = time.monotonic() + args.timeout
    reason = "not attempted"
    while time.monotonic() < deadline:
        try:
            with psycopg.connect(url, connect_timeout=3, autocommit=True) as connection:
                if not args.schema:
                    print("database accepts connections", flush=True)
                    return 0
                try:
                    ready = connection.execute(SCHEMA_READY).fetchone()[0]
                except (psycopg.errors.UndefinedTable, psycopg.errors.InsufficientPrivilege):
                    # No schema yet, or the roles Job has not granted this role its privileges yet.
                    ready = False
                if ready:
                    print("database schema and reference index are ready", flush=True)
                    return 0
                reason = "migrations or the role grants have not finished"
        except psycopg.OperationalError as exc:
            reason = str(exc).strip().splitlines()[0]
        print(f"waiting for database: {reason}", flush=True)
        time.sleep(2)
    print(f"gave up after {args.timeout:.0f}s: {reason}", file=sys.stderr, flush=True)
    return 1


if __name__ == "__main__":
    sys.exit(main())

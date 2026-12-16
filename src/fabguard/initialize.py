"""Initialize the local PostgreSQL runtime, checkpoints, and reviewed references."""

from __future__ import annotations

import argparse
import hashlib
import time
from pathlib import Path

import psycopg

from .config import RuntimeSettings
from .graph import postgres_saver_factory
from .retrieval import index_reference_corpus

# Arbitrary constant shared by every fabguard-init process.
INIT_ADVISORY_LOCK_KEY = 0x46414247696E6974 & 0x7FFFFFFFFFFFFFFF
INIT_LOCK_TIMEOUT_SECONDS = 300

# A record of what ran, not a gate. Every script is idempotent SQL and still runs on every start, so
# a deploy can read this table to see which migrations an old database last went through and with
# which file contents (sha256), but nothing is skipped because of it.
LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    filename varchar(200) PRIMARY KEY,
    sha256 varchar(64) NOT NULL,
    first_applied_at timestamptz NOT NULL DEFAULT now(),
    last_applied_at timestamptz NOT NULL DEFAULT now()
)
"""
LEDGER_UPSERT = """
INSERT INTO schema_migrations (filename, sha256) VALUES (%s, %s)
ON CONFLICT (filename) DO UPDATE SET sha256 = EXCLUDED.sha256, last_applied_at = now()
"""


def _acquire_init_lock(connection: psycopg.Connection) -> None:
    """Poll for the lock instead of blocking in ``pg_advisory_lock``.

    A blocked ``pg_advisory_lock`` is a long-running statement, and the checkpointer's
    ``CREATE INDEX CONCURRENTLY`` waits for every older running statement to finish. With the
    waiters blocked and the lock holder running that index build, the two deadlock.
    """
    deadline = time.monotonic() + INIT_LOCK_TIMEOUT_SECONDS
    while True:
        row = connection.execute(
            "SELECT pg_try_advisory_lock(%s)", (INIT_ADVISORY_LOCK_KEY,)
        ).fetchone()
        if row and row[0]:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("timed out waiting for another fabguard-init to finish")
        time.sleep(0.2)


def initialize_runtime(
    settings: RuntimeSettings,
    *,
    migrations: str | Path = "migrations",
    corpus: str | Path = "references/corpus.json",
) -> int:
    scripts = sorted(Path(migrations).glob("[0-9]*.sql"))
    if not scripts:
        raise ValueError("no runtime migrations found; run from the project directory")
    database_url = settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    # The scripts are idempotent but CREATE ... IF NOT EXISTS is not race-safe in PostgreSQL,
    # so concurrent inits (one per replica, task or Job) take a session advisory lock and
    # run strictly one after another. The lock is released when this connection closes.
    with psycopg.connect(database_url, autocommit=True, connect_timeout=5) as connection:
        _acquire_init_lock(connection)
        connection.execute(LEDGER_DDL)
        for script in scripts:
            content = script.read_bytes()
            connection.execute(content.decode("utf-8"))
            connection.execute(LEDGER_UPSERT, (script.name, hashlib.sha256(content).hexdigest()))
        with postgres_saver_factory(settings.checkpoint_url) as saver:
            saver.setup()
        return index_reference_corpus(settings.database_url, corpus)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--migrations", default="migrations")
    parser.add_argument("--corpus", default="references/corpus.json")
    args = parser.parse_args()
    count = initialize_runtime(RuntimeSettings(), migrations=args.migrations, corpus=args.corpus)
    print(f"Runtime initialized; indexed {count} reviewed passages.")


if __name__ == "__main__":
    main()

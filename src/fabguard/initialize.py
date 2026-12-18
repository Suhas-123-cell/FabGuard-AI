"""Initialize the local PostgreSQL runtime, checkpoints, and reviewed references."""

from __future__ import annotations

import argparse
import hashlib
import logging
import time
from pathlib import Path

import psycopg

from .config import ConfigurationError, RuntimeSettings, exit_on_configuration_error
from .graph import postgres_saver_factory
from .retrieval import index_reference_corpus

logger = logging.getLogger(__name__)

# Arbitrary constant shared by every fabguard-init process.
INIT_ADVISORY_LOCK_KEY = 0x46414247696E6974 & 0x7FFFFFFFFFFFFFFF
INIT_LOCK_TIMEOUT_SECONDS = 300

# What ran, and with which file contents (sha256). A script recorded with the same hash is skipped:
# even a no-op ``ADD COLUMN IF NOT EXISTS`` takes ACCESS EXCLUSIVE on a live table. A recorded
# script whose file has since changed stops the run (``MigrationDrift``): an applied migration is
# history, so a change goes in a new numbered file.
#
# A database initialized before this ledger existed has no rows, so its scripts run once more
# (they are all idempotent) and are recorded.
# A DDL statement waits for ACCESS EXCLUSIVE, and every new query on that table queues behind the
# wait, so a script must not wait long: it gives up after the timeout and is tried again.
MIGRATION_LOCK_TIMEOUT_MS = 5_000
MIGRATION_LOCK_ATTEMPTS = 6
MIGRATION_LOCK_RETRY_SECONDS = 5.0


class MigrationDrift(RuntimeError):
    """An applied migration file no longer matches the hash recorded when it ran."""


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


def _apply_script(connection: psycopg.Connection, script: Path, content: bytes) -> None:
    """Run one script under a lock timeout, trying again while a reader holds the table."""
    for attempt in range(1, MIGRATION_LOCK_ATTEMPTS + 1):
        try:
            connection.execute(content.decode("utf-8"))
            return
        except psycopg.errors.LockNotAvailable:
            # A script that opens its own BEGIN is left in an aborted transaction.
            connection.execute("ROLLBACK")
            if attempt == MIGRATION_LOCK_ATTEMPTS:
                raise
            logger.warning(
                "migration waited too long for a table lock; trying again",
                extra={"migration": script.name, "attempt": attempt},
            )
            time.sleep(MIGRATION_LOCK_RETRY_SECONDS)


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
    runtime_url = settings.require_database_url()
    scripts = sorted(Path(migrations).glob("[0-9]*.sql"))
    if not scripts:
        raise ValueError("no runtime migrations found; run from the project directory")
    database_url = runtime_url.replace("postgresql+psycopg://", "postgresql://", 1)
    # The scripts are idempotent but CREATE ... IF NOT EXISTS is not race-safe in PostgreSQL,
    # so concurrent inits (one per replica, task or Job) take a session advisory lock and
    # run strictly one after another. The lock is released when this connection closes.
    with psycopg.connect(database_url, autocommit=True, connect_timeout=5) as connection:
        _acquire_init_lock(connection)
        connection.execute(LEDGER_DDL)
        recorded: dict[str, str] = dict(
            connection.execute("SELECT filename, sha256 FROM schema_migrations").fetchall()
        )
        contents = {script: script.read_bytes() for script in scripts}
        # Check every file before running any, so a drifted file never leaves a half-applied set.
        for script, content in contents.items():
            digest = hashlib.sha256(content).hexdigest()
            if script.name in recorded and recorded[script.name] != digest:
                raise MigrationDrift(
                    f"{script.name} changed after it was applied (recorded sha256 "
                    f"{recorded[script.name][:12]}, file {digest[:12]}); put the change in a new "
                    "numbered migration instead of editing an applied one"
                )
        connection.execute(f"SET lock_timeout = {int(MIGRATION_LOCK_TIMEOUT_MS)}")
        for script, content in contents.items():
            digest = hashlib.sha256(content).hexdigest()
            if recorded.get(script.name) == digest:
                continue
            _apply_script(connection, script, content)
            connection.execute(LEDGER_UPSERT, (script.name, digest))
        connection.execute("RESET lock_timeout")
        with postgres_saver_factory(settings.checkpoint_url) as saver:
            saver.setup()
        return index_reference_corpus(runtime_url, corpus)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--migrations", default="migrations")
    parser.add_argument("--corpus", default="references/corpus.json")
    args = parser.parse_args()
    try:
        count = initialize_runtime(
            RuntimeSettings(), migrations=args.migrations, corpus=args.corpus
        )
    except ConfigurationError as exc:
        exit_on_configuration_error("fabguard-init", exc)
    print(f"Runtime initialized; indexed {count} reviewed passages.")


if __name__ == "__main__":
    main()

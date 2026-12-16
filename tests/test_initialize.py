"""fabguard-init must be safe to run from several processes at once."""

from __future__ import annotations

import hashlib
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from fabguard import initialize as initialize_module
from fabguard.config import RuntimeSettings
from fabguard.initialize import MigrationDrift, initialize_runtime


@pytest.fixture
def fresh_database():
    url = os.getenv("FABGUARD_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("set FABGUARD_TEST_POSTGRES_URL for real PostgreSQL end-to-end coverage")
    name = f"init_{uuid4().hex[:12]}"
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    base = url.rsplit("/", 1)[0]
    try:
        yield f"{base}/{name}"
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            connection.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


def test_concurrent_init_runs_all_succeed_on_a_fresh_database(fresh_database):
    """Six simultaneous inits (one per replica or task) used to fail five of six."""
    settings = RuntimeSettings(
        _env_file=None,
        database_url=fresh_database.replace("postgresql://", "postgresql+psycopg://"),
        checkpoint_database_url=fresh_database,
    )
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: initialize_runtime(settings), range(6)))
    assert len(set(results)) == 1 and results[0] > 0
    with psycopg.connect(fresh_database) as connection:
        columns = {
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'event_deliveries'"
            )
        }
    assert "available_at" in columns


def test_init_records_every_migration_in_the_ledger(fresh_database):
    settings = RuntimeSettings(
        _env_file=None,
        database_url=fresh_database.replace("postgresql://", "postgresql+psycopg://"),
        checkpoint_database_url=fresh_database,
    )
    initialize_runtime(settings)
    initialize_runtime(settings)  # one row per file, and an applied file is not run again
    expected = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in Path("migrations").glob("[0-9]*.sql")
    }
    with psycopg.connect(fresh_database) as connection:
        rows = dict(connection.execute("SELECT filename, sha256 FROM schema_migrations"))
        reapplied = connection.execute(
            "SELECT count(*) FROM schema_migrations WHERE last_applied_at > first_applied_at"
        ).fetchone()
    assert rows == expected
    assert reapplied is not None and reapplied[0] == 0


def _settings(url: str) -> RuntimeSettings:
    return RuntimeSettings(
        _env_file=None,
        database_url=url.replace("postgresql://", "postgresql+psycopg://"),
        checkpoint_database_url=url,
    )


def _copy_migrations(tmp_path: Path) -> Path:
    target = tmp_path / "migrations"
    shutil.copytree("migrations", target)
    return target


def test_an_applied_migration_is_not_run_again(fresh_database, tmp_path):
    settings = _settings(fresh_database)
    migrations = _copy_migrations(tmp_path)
    initialize_runtime(settings, migrations=migrations)
    with psycopg.connect(fresh_database, autocommit=True) as connection:
        connection.execute("ALTER TABLE event_deliveries DROP COLUMN available_at")
    initialize_runtime(settings, migrations=migrations)
    with psycopg.connect(fresh_database) as connection:
        columns = {
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'event_deliveries'"
            )
        }
    # 005 is recorded with an unchanged hash, so it is skipped rather than re-executed.
    assert "available_at" not in columns


def test_a_new_migration_is_applied_and_recorded(fresh_database, tmp_path):
    settings = _settings(fresh_database)
    migrations = _copy_migrations(tmp_path)
    initialize_runtime(settings, migrations=migrations)
    (migrations / "999_extra.sql").write_text("CREATE TABLE init_extra (id integer);")
    initialize_runtime(settings, migrations=migrations)
    with psycopg.connect(fresh_database) as connection:
        recorded = {row[0] for row in connection.execute("SELECT filename FROM schema_migrations")}
        table = connection.execute("SELECT to_regclass('init_extra')").fetchone()
    assert "999_extra.sql" in recorded
    assert table is not None and table[0] is not None


def test_an_edited_applied_migration_stops_init_and_keeps_the_recorded_hash(
    fresh_database, tmp_path
):
    settings = _settings(fresh_database)
    migrations = _copy_migrations(tmp_path)
    initialize_runtime(settings, migrations=migrations)
    with psycopg.connect(fresh_database) as connection:
        before = dict(connection.execute("SELECT filename, sha256 FROM schema_migrations"))
    edited = migrations / "005_delivery_backoff.sql"
    edited.write_text(edited.read_text() + "\n-- edited after it was applied\n")
    (migrations / "999_extra.sql").write_text("CREATE TABLE init_extra (id integer);")

    with pytest.raises(MigrationDrift, match="005_delivery_backoff.sql"):
        initialize_runtime(settings, migrations=migrations)

    with psycopg.connect(fresh_database) as connection:
        after = dict(connection.execute("SELECT filename, sha256 FROM schema_migrations"))
        table = connection.execute("SELECT to_regclass('init_extra')").fetchone()
    assert after == before  # the hash was not overwritten
    assert table is not None and table[0] is None  # and nothing after the drift ran


def _hold_a_reader(url: str, release: threading.Event, ready: threading.Event) -> None:
    with psycopg.connect(url) as reader:
        reader.execute("SELECT count(*) FROM event_deliveries").fetchone()
        ready.set()
        release.wait(30)


def test_a_migration_gives_up_on_a_lock_instead_of_queueing_behind_a_reader(
    fresh_database, tmp_path, monkeypatch
):
    """A plain reader transaction blocks ALTER TABLE, and a queued ALTER blocks every new reader."""
    settings = _settings(fresh_database)
    migrations = _copy_migrations(tmp_path)
    initialize_runtime(settings, migrations=migrations)
    (migrations / "999_alter.sql").write_text(
        "ALTER TABLE event_deliveries ADD COLUMN extra_marker integer;"
    )
    monkeypatch.setattr(initialize_module, "MIGRATION_LOCK_TIMEOUT_MS", 200)
    monkeypatch.setattr(initialize_module, "MIGRATION_LOCK_ATTEMPTS", 2)
    monkeypatch.setattr(initialize_module, "MIGRATION_LOCK_RETRY_SECONDS", 0.05)
    release, ready = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_a_reader, args=(fresh_database, release, ready))
    holder.start()
    try:
        assert ready.wait(10)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            initialize_runtime(settings, migrations=migrations)
        with psycopg.connect(fresh_database) as connection:
            recorded = {r[0] for r in connection.execute("SELECT filename FROM schema_migrations")}
        assert "999_alter.sql" not in recorded
    finally:
        release.set()
        holder.join()


def test_a_migration_retries_once_the_lock_is_free(fresh_database, tmp_path, monkeypatch):
    settings = _settings(fresh_database)
    migrations = _copy_migrations(tmp_path)
    initialize_runtime(settings, migrations=migrations)
    (migrations / "999_alter.sql").write_text(
        "BEGIN;\nALTER TABLE event_deliveries ADD COLUMN extra_marker integer;\nCOMMIT;"
    )
    monkeypatch.setattr(initialize_module, "MIGRATION_LOCK_TIMEOUT_MS", 200)
    monkeypatch.setattr(initialize_module, "MIGRATION_LOCK_ATTEMPTS", 20)
    monkeypatch.setattr(initialize_module, "MIGRATION_LOCK_RETRY_SECONDS", 0.1)
    release, ready = threading.Event(), threading.Event()
    holder = threading.Thread(target=_hold_a_reader, args=(fresh_database, release, ready))
    holder.start()
    assert ready.wait(10)
    threading.Timer(1.0, release.set).start()
    try:
        initialize_runtime(settings, migrations=migrations)
    finally:
        release.set()
        holder.join()
    with psycopg.connect(fresh_database) as connection:
        columns = {
            row[0]
            for row in connection.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'event_deliveries'"
            )
        }
    assert "extra_marker" in columns

"""fabguard-init must be safe to run from several processes at once."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from fabguard.config import RuntimeSettings
from fabguard.initialize import initialize_runtime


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
    """SEC-4: six simultaneous inits (one per replica or task) used to fail five of six."""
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

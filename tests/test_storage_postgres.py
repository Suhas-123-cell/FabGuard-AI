"""Storage guarantees that only a real PostgreSQL can prove.

SQLite ignores ``FOR UPDATE``, ``SKIP LOCKED`` and column lengths, so the unit tests cannot see a
regression that drops a row lock or lets the SQL schema drift from the SQLAlchemy metadata. These
tests run against the ``postgres_runtime`` fixture (set ``FABGUARD_TEST_POSTGRES_URL``).
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import (
    DateTime,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.types import JSON

from fabguard.storage import (
    MAX_APPROVAL_KEY_LENGTH,
    Database,
    metadata,
    tickets,
)

THREADS = 12
ROUNDS = 5


def register(db: Database) -> str:
    path = db.artifact_root / "recording.bin"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"signal")
    return db.register_artifact(
        artifact_key="recording:0001", path=path, sha256=hashlib.sha256(b"signal").hexdigest()
    )


def ingest(db: Database, artifact_id: str, key: str) -> tuple[dict[str, Any], bool]:
    return db.ingest_event(
        delivery_key=key,
        evidence_artifact_id=artifact_id,
        prediction={"score": 0.8, "threshold": 0.4, "decision": "abnormal"},
        evidence_version="ev1",
        model_version="m1",
        graph_version="g1",
        prompt_version="p1",
    )


def in_parallel(count: int, work: Callable[[int], Any]) -> list[Any]:
    """Run ``work(i)`` on ``count`` threads released together; re-raise the first failure."""
    barrier = threading.Barrier(count)

    def run(index: int) -> Any:
        barrier.wait(timeout=30)
        return work(index)

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(run, range(count)))


def ready_incident(db: Database, key: str = "event:00000001") -> str:
    incident, _ = ingest(db, register(db), key)
    db.save_report(
        incident["id"],
        revision=1,
        status="ready",
        content={"observations": [], "guidance": []},
        ticket_draft={"title": "Inspect"},
    )
    return incident["id"]


def test_concurrent_approvals_create_exactly_one_ticket(postgres_runtime):
    """The documented contract: every caller gets 200 with the one ticket, whoever the reviewer."""
    _, db = postgres_runtime

    for round_number in range(ROUNDS):
        incident_id = ready_incident(db, f"event:round{round_number:04d}")

        def approve(index: int, incident_id: str = incident_id, round_number: int = round_number):
            # Not caught: a Conflict here is a failure, not an acceptable loser.
            return db.approve_ticket(
                incident_id,
                report_revision=1,
                reviewer_id=f"reviewer-{index}",
                action="create_internal_ticket",
                idempotency_key=f"approval:{round_number:04d}{index:04d}",
            )

        results = in_parallel(THREADS, approve)
        assert all(isinstance(r, tuple) for r in results)
        assert [created for _, created in results].count(True) == 1
        assert len({ticket["id"] for ticket, _ in results}) == 1
        with db.engine.connect() as conn:
            assert (
                conn.execute(
                    text("SELECT count(*) FROM tickets WHERE incident_id = :i"), {"i": incident_id}
                ).scalar_one()
                == 1
            )


def test_concurrent_ingest_of_one_key_creates_one_incident(postgres_runtime):
    _, db = postgres_runtime
    artifact_id = register(db)

    results = in_parallel(THREADS, lambda _: ingest(db, artifact_id, "event:duplicate1"))

    assert sum(1 for _, created in results if created) == 1
    assert len({incident["id"] for incident, _ in results}) == 1
    with db.engine.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM incidents")).scalar_one() == 1
        assert conn.execute(text("SELECT count(*) FROM event_deliveries")).scalar_one() == 1


def test_concurrent_workers_never_claim_the_same_delivery(postgres_runtime):
    _, db = postgres_runtime
    artifact_id = register(db)
    total = 9
    for index in range(total):
        ingest(db, artifact_id, f"event:claim{index:04d}")

    def drain(worker_index: int) -> list[str]:
        claimed = []
        while (event := db.claim_event(f"worker-{worker_index}", lease_seconds=60)) is not None:
            claimed.append(event.id)
        return claimed

    claims = [event_id for batch in in_parallel(6, drain) for event_id in batch]
    assert len(claims) == total
    assert len(set(claims)) == total


def test_simultaneous_first_claims_each_get_a_different_delivery(postgres_runtime):
    """SKIP LOCKED: a worker that loses the race for the oldest row takes the next one.

    Without it, the losers would wait on the winner's row or come back empty-handed although
    plenty of work is queued.
    """
    _, db = postgres_runtime
    artifact_id = register(db)
    workers = 6
    for index in range(workers * 2):
        ingest(db, artifact_id, f"event:first{index:04d}")

    events = in_parallel(workers, lambda i: db.claim_event(f"worker-{i}", lease_seconds=60))

    assert all(event is not None for event in events)
    assert len({event.id for event in events}) == workers


def test_approval_key_at_the_documented_maximum_fits_the_ticket_column(postgres_runtime):
    """The ticket stores ``ticket:<key>`` in varchar(200); a 200-character key used to 503."""
    _, db = postgres_runtime
    incident_id = ready_incident(db)
    key = "k" * MAX_APPROVAL_KEY_LENGTH
    ticket, created = db.approve_ticket(
        incident_id,
        report_revision=1,
        reviewer_id="reviewer-1",
        action="create_internal_ticket",
        idempotency_key=key,
    )
    assert created is True and ticket["idempotency_key"] == f"ticket:{key}"
    assert len(ticket["idempotency_key"]) == 200
    with pytest.raises(ValueError):
        db.approve_ticket(
            incident_id,
            report_revision=1,
            reviewer_id="reviewer-1",
            action="create_internal_ticket",
            idempotency_key="k" * (MAX_APPROVAL_KEY_LENGTH + 1),
        )


def _expected_type(column) -> tuple[str, int | None]:
    kind = column.type
    if isinstance(kind, String) and not isinstance(kind, Text):
        return "character varying", kind.length
    if isinstance(kind, Text):
        return "text", None
    if isinstance(kind, Integer):
        return "integer", None
    if isinstance(kind, DateTime):
        assert kind.timezone, f"{column} must be timezone-aware"
        return "timestamp with time zone", None
    if isinstance(kind, JSON):
        return "jsonb", None
    raise AssertionError(f"no PostgreSQL mapping for {column.table.name}.{column.name}: {kind}")


def test_sql_migrations_and_sqlalchemy_metadata_agree(postgres_runtime):
    """Column names, types, lengths and nullability must match what fabguard-init created."""
    _, db = postgres_runtime
    with db.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT table_name, column_name, data_type, character_maximum_length, is_nullable "
                "FROM information_schema.columns WHERE table_schema = current_schema()"
            )
        ).all()
        unique_sets = {
            (table, tuple(columns))
            for table, columns in conn.execute(
                text(
                    "SELECT t.relname, array_agg(a.attname::text ORDER BY a.attname) "
                    "FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid "
                    "JOIN pg_namespace n ON n.oid = t.relnamespace "
                    "JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(i.indkey) "
                    "WHERE n.nspname = current_schema() AND i.indisunique "
                    "GROUP BY t.relname, i.indexrelid"
                )
            )
        }
        indexes = {
            name
            for (name,) in conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
            )
        }
    actual: dict[tuple[str, str], tuple[str, int | None, bool]] = {
        (table, column): (data_type, length, nullable == "YES")
        for table, column, data_type, length, nullable in rows
    }
    problems: list[str] = []
    for table in metadata.sorted_tables:
        for column in table.columns:
            found = actual.pop((table.name, column.name), None)
            if found is None:
                problems.append(f"{table.name}.{column.name} is missing from PostgreSQL")
                continue
            data_type, length = _expected_type(column)
            expected = (data_type, length, bool(column.nullable))
            if found != expected:
                problems.append(f"{table.name}.{column.name}: SQL has {found}, metadata {expected}")
        for constraint in table.constraints:
            if not isinstance(constraint, UniqueConstraint | PrimaryKeyConstraint):
                continue
            columns = tuple(sorted(c.name for c in constraint.columns))
            if (table.name, columns) not in unique_sets:
                problems.append(f"{table.name}: no unique index on {columns}")
        for column in table.columns:
            if column.unique and (table.name, (column.name,)) not in unique_sets:
                problems.append(f"{table.name}.{column.name}: no unique index")
        for index in table.indexes:
            if index.name not in indexes:
                problems.append(f"{table.name}: index {index.name} is missing")
    tables = {table.name for table in metadata.sorted_tables}
    problems += [
        f"{t}.{c} exists in PostgreSQL but not in the metadata" for t, c in actual if t in tables
    ]
    assert not problems, "\n".join(problems)
    assert tickets.c.idempotency_key.type.length == 200


def test_migrations_are_numbered_contiguously_and_apply_in_filename_order():
    """``fabguard-init`` sorts by filename and keeps no ledger, so the numbering is the order."""
    names = sorted(p.name for p in Path("migrations").glob("[0-9]*.sql"))
    numbers = [int(re.match(r"(\d+)_", name).group(1)) for name in names]  # type: ignore[union-attr]
    assert numbers == list(range(1, len(numbers) + 1)), names
    assert len({n for n in numbers}) == len(numbers)


def test_dead_lettered_delivery_leaves_no_running_revision_on_postgres(postgres_runtime):
    """The stuck-incident probe: dead delivery, revision 'running', 409 on every new request."""
    _, db = postgres_runtime
    incident, _ = ingest(db, register(db), "event:00000001")
    event = db.claim_event("worker-a", max_attempts=1)
    assert event is not None
    db.mark_investigation_running(db.get_investigation_revision(incident["id"], 1)["id"])

    assert db.fail_event(event.id, "worker-a", "boom", max_attempts=1) == "dead"

    assert db.get_investigation_revision(incident["id"], 1)["status"] == "failed"
    assert db.get_incident(incident["id"])["state"] == "failed"
    revision, created = db.request_investigation(incident["id"], request_key="retry:00000001")
    assert created is True and revision["revision"] == 2


def test_expired_lease_at_the_attempt_limit_keeps_a_saved_report_on_postgres(postgres_runtime):
    """Killed between save_report and finish_event with no attempts left: nothing may fail."""
    _, db = postgres_runtime
    incident, _ = ingest(db, register(db), "event:00000001")
    event = db.claim_event("worker-a", max_attempts=1)
    assert event is not None
    db.mark_investigation_running(db.get_investigation_revision(incident["id"], 1)["id"])
    db.save_report(
        incident["id"],
        revision=1,
        status="ready",
        content={"summary": "outer race wear"},
        ticket_draft={"title": "Inspect bearing"},
    )
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE event_deliveries SET lease_expires_at = now() - interval '5 seconds' "
                "WHERE id = :id"
            ),
            {"id": event.id},
        )

    assert db.claim_event("worker-b", max_attempts=1) is None

    with db.engine.connect() as conn:
        status = conn.execute(
            text("SELECT status FROM event_deliveries WHERE id = :id"), {"id": event.id}
        ).scalar_one()
    assert status == "completed"
    assert db.get_investigation_revision(incident["id"], 1)["status"] == "completed"
    assert db.get_incident(incident["id"])["state"] == "review"


def test_incident_lock_is_exclusive_across_connections(postgres_runtime):
    """Two workers on one incident: the second must be told so, not run beside the first."""
    _, db = postgres_runtime
    incident, _ = ingest(db, register(db), "event:00000001")
    other, _ = ingest(db, register(db), "event:00000002")
    with db.incident_lock(incident["id"]) as first:
        assert first is not None
        with db.incident_lock(incident["id"]) as second:
            assert second is None
        # A different incident is independent.
        with db.incident_lock(other["id"]) as unrelated:
            assert unrelated is not None
    # Released with the holder, so the next claimant gets it.
    with db.incident_lock(incident["id"]) as again:
        assert again is not None


def _delivery(db: Database) -> dict[str, Any]:
    with db.engine.connect() as conn:
        return dict(conn.execute(text("SELECT * FROM event_deliveries")).mappings().one())


def test_release_event_refunds_the_attempt_and_never_goes_below_zero(postgres_runtime):
    _, db = postgres_runtime
    ingest(db, register(db), "event:00000001")
    for _ in range(3):
        event = db.claim_event("worker-a")
        assert event is not None and event.attempts == 1
        db.release_event(event.id, "worker-a", "incident is locked")
        assert _delivery(db)["attempts"] == 0
    event = db.claim_event("worker-a")
    assert event is not None
    with db.engine.begin() as conn:
        conn.execute(text("UPDATE event_deliveries SET attempts = 0"))
    db.release_event(event.id, "worker-a", "incident is locked")
    assert _delivery(db)["attempts"] == 0


def test_infrastructure_releases_are_capped_on_postgres(postgres_runtime):
    _, db = postgres_runtime
    incident, _ = ingest(db, register(db), "event:00000001")
    results = []
    for _ in range(2):
        event = db.claim_event("worker-a")
        assert event is not None and event.attempts == 1
        results.append(
            db.release_event_for_infrastructure(event.id, "worker-a", "outage", max_releases=2)
        )
    assert results == ["released", "dead"]
    row = _delivery(db)
    assert row["status"] == "dead" and row["infrastructure_releases"] == 2
    assert db.get_incident(incident["id"])["state"] == "failed"


def test_incident_list_filters_by_state_and_counts_tickets_on_postgres(postgres_runtime):
    _, db = postgres_runtime
    artifact_id = register(db)
    waiting, _ = ingest(db, artifact_id, "event:00000001")
    approved, _ = ingest(db, artifact_id, "event:00000002")
    ingest(db, artifact_id, "event:00000003")
    for incident in (waiting, approved):
        db.save_report(
            incident["id"], revision=1, status="ready", content={}, ticket_draft={"title": "x"}
        )
    db.approve_ticket(
        approved["id"],
        report_revision=1,
        reviewer_id="op-1",
        action="create_internal_ticket",
        idempotency_key="approval:list-0001",
    )

    rows = {row["id"]: row for row in db.list_incidents(state="review")}
    assert set(rows) == {waiting["id"], approved["id"]}
    assert rows[waiting["id"]]["ticket_count"] == 0 and rows[approved["id"]]["ticket_count"] == 1
    assert len(db.list_incidents()) == 3
    assert len(db.list_incidents(limit=2, offset=2)) == 1

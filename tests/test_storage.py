from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, update

from fabguard.storage import (
    ArtifactUnavailable,
    Conflict,
    Database,
    StaleRevision,
    event_deliveries,
    utcnow,
)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(f"sqlite:///{tmp_path / 'test.db'}", artifact_root=tmp_path / "artifacts")
    database.artifact_root.mkdir()
    database.create_schema_for_tests()
    return database


def artifact(db: Database) -> str:
    path = db.artifact_root / "recording.bin"
    path.write_bytes(b"signal")
    return db.register_artifact(
        artifact_key="recording:0001", path=path, sha256=hashlib.sha256(b"signal").hexdigest()
    )


def ingest(db: Database, artifact_id: str, key: str = "event:00000001"):
    return db.ingest_event(
        delivery_key=key,
        evidence_artifact_id=artifact_id,
        prediction={"score": 0.8, "threshold": 0.4, "decision": "abnormal"},
        evidence_version="ev1",
        model_version="m1",
        graph_version="g1",
        prompt_version="p1",
    )


def test_duplicate_delivery_returns_one_incident_and_rejects_changed_payload(db: Database):
    artifact_id = artifact(db)
    first, created = ingest(db, artifact_id)
    second, duplicate_created = ingest(db, artifact_id)
    assert created is True and duplicate_created is False
    assert first["id"] == second["id"]
    with pytest.raises(Conflict):
        db.ingest_event(
            delivery_key="event:00000001",
            evidence_artifact_id=artifact_id,
            prediction={"score": 0.1},
            evidence_version="ev1",
            model_version="m1",
            graph_version="g1",
            prompt_version="p1",
        )


def test_report_revision_and_approval_are_immutable_and_idempotent(db: Database):
    incident, _ = ingest(db, artifact(db))
    db.save_report(
        incident["id"],
        revision=1,
        status="ready",
        content={"observations": [], "guidance": []},
        ticket_draft={"title": "Inspect"},
    )
    ticket, created = db.approve_ticket(
        incident["id"],
        report_revision=1,
        reviewer_id="operator-1",
        action="create_internal_ticket",
        idempotency_key="approval:0001",
    )
    duplicate, duplicate_created = db.approve_ticket(
        incident["id"],
        report_revision=1,
        reviewer_id="operator-1",
        action="create_internal_ticket",
        idempotency_key="approval:0001",
    )
    assert created is True and duplicate_created is False and duplicate["id"] == ticket["id"]
    db.request_investigation(incident["id"], request_key="revision:0002")
    late_retry, late_retry_created = db.approve_ticket(
        incident["id"],
        report_revision=1,
        reviewer_id="operator-1",
        action="create_internal_ticket",
        idempotency_key="approval:0001",
    )
    assert late_retry_created is False and late_retry["id"] == ticket["id"]
    with pytest.raises(StaleRevision):
        db.approve_ticket(
            incident["id"],
            report_revision=1,
            reviewer_id="operator-2",
            action="create_internal_ticket",
            idempotency_key="approval:0002",
        )
    db.save_report(
        incident["id"],
        revision=2,
        status="ready",
        content={"observations": ["new"]},
        ticket_draft={"title": "Inspect again"},
    )
    with pytest.raises(StaleRevision):
        db.approve_ticket(
            incident["id"],
            report_revision=1,
            reviewer_id="operator-2",
            action="create_internal_ticket",
            idempotency_key="approval:0003",
        )


def test_artifact_paths_cannot_escape_root(db: Database, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.write_text("private")
    with pytest.raises(ValueError, match="escapes"):
        db.register_artifact(
            artifact_key="artifact:escape",
            path=outside,
            sha256=hashlib.sha256(b"private").hexdigest(),
        )


def test_registered_artifact_is_content_addressed_and_verified(db: Database):
    source = db.artifact_root / "mutable.bin"
    source.write_bytes(b"original")
    artifact_id = db.register_artifact(
        artifact_key="artifact:immutable",
        path=source,
        sha256=hashlib.sha256(b"original").hexdigest(),
    )
    source.write_bytes(b"tampered")

    resolved = db.resolve_artifact(artifact_id)

    assert resolved.read_bytes() == b"original"
    assert resolved != source


def test_second_reviewer_gets_the_existing_ticket(db: Database):
    incident, _ = ingest(db, artifact(db))
    db.save_report(
        incident["id"],
        revision=1,
        status="ready",
        content={"observations": [], "guidance": []},
        ticket_draft={"title": "Inspect"},
    )
    first, created = db.approve_ticket(
        incident["id"],
        report_revision=1,
        reviewer_id="operator-1",
        action="create_internal_ticket",
        idempotency_key="approval:0001",
    )
    second, second_created = db.approve_ticket(
        incident["id"],
        report_revision=1,
        reviewer_id="operator-2",
        action="create_internal_ticket",
        idempotency_key="approval:0002",
    )

    assert created is True and second_created is False
    assert second["id"] == first["id"]


def test_released_event_keeps_its_attempt_budget(db: Database):
    ingest(db, artifact(db))
    for _ in range(5):
        event = db.claim_event("worker-a")
        assert event is not None
        db.release_event(event.id, "worker-a", "incident is locked")

    claimed = db.claim_event("worker-a")
    assert claimed is not None
    assert db.fail_event(claimed.id, "worker-a", "boom", max_attempts=2) == "pending"


def expire_lease(db: Database, event_id: str) -> None:
    with db.engine.begin() as conn:
        conn.execute(
            update(event_deliveries)
            .where(event_deliveries.c.id == event_id)
            .values(lease_expires_at=utcnow() - timedelta(seconds=5))
        )


def test_delivery_that_keeps_killing_its_worker_is_dead_lettered(db: Database):
    """Attempts are enforced when an expired lease is reclaimed."""
    incident, _ = ingest(db, artifact(db))
    claimed_attempts = []
    for _ in range(3):
        event = db.claim_event("worker-a", max_attempts=3)
        assert event is not None
        claimed_attempts.append(event.attempts)
        db.mark_investigation_running(db.get_investigation_revision(incident["id"], 1)["id"])
        expire_lease(db, event.id)  # the worker was OOM-killed: no fail_event, no release
    assert claimed_attempts == [1, 2, 3]

    assert db.claim_event("worker-b", max_attempts=3) is None
    with db.engine.connect() as conn:
        row = conn.execute(select(event_deliveries)).mappings().one()
    assert row["status"] == "dead" and "attempts" in row["last_error"]
    assert db.get_investigation_revision(incident["id"], 1)["status"] == "failed"
    assert db.get_incident(incident["id"])["state"] == "failed"
    assert db.claim_event("worker-b", max_attempts=3) is None


def test_dead_lettering_skips_to_the_next_claimable_delivery(db: Database):
    first, _ = ingest(db, artifact(db), key="event:00000001")
    second, _ = ingest(db, artifact(db), key="event:00000002")
    for _ in range(2):
        event = db.claim_event("worker-a", max_attempts=2)
        assert event is not None and event.incident_id == first["id"]
        expire_lease(db, event.id)
    follow_up = db.claim_event("worker-b", max_attempts=2)
    assert follow_up is not None and follow_up.incident_id == second["id"]
    assert db.get_incident(first["id"])["state"] == "failed"


def test_released_event_waits_out_its_delay(db: Database):
    ingest(db, artifact(db))
    event = db.claim_event("worker-a")
    assert event is not None
    db.release_event(event.id, "worker-a", "incident is locked", delay_seconds=60)
    assert db.claim_event("worker-b") is None
    with db.engine.begin() as conn:
        conn.execute(update(event_deliveries).values(available_at=utcnow() - timedelta(seconds=1)))
    assert db.claim_event("worker-b") is not None


def test_failed_event_backs_off_before_its_next_attempt(db: Database):
    ingest(db, artifact(db))
    event = db.claim_event("worker-a")
    assert event is not None
    assert db.fail_event(event.id, "worker-a", "boom", retry_delay_seconds=60) == "pending"
    assert db.claim_event("worker-b") is None


def test_contended_delivery_does_not_block_younger_incidents(db: Database):
    """A delayed oldest delivery must not hide the ones queued behind it."""
    first, _ = ingest(db, artifact(db), key="event:00000001")
    second, _ = ingest(db, artifact(db), key="event:00000002")
    event = db.claim_event("worker-a")
    assert event is not None and event.incident_id == first["id"]
    db.release_event(event.id, "worker-a", "incident is locked", delay_seconds=30)
    follow_up = db.claim_event("worker-b")
    assert follow_up is not None and follow_up.incident_id == second["id"]


def test_second_investigation_is_refused_while_one_is_in_flight(db: Database):
    """An analyst cannot queue unbounded revisions or make a report stale."""
    incident, _ = ingest(db, artifact(db))
    # Revision 1 is still pending, so a different key must conflict.
    with pytest.raises(Conflict, match="in progress"):
        db.request_investigation(incident["id"], request_key="analyst:retry-0001")
    revision = db.get_investigation_revision(incident["id"], 1)
    db.mark_investigation_running(revision["id"])
    with pytest.raises(Conflict, match="in progress"):
        db.request_investigation(incident["id"], request_key="analyst:retry-0002")
    db.save_report(
        incident["id"], revision=1, status="ready", content={}, ticket_draft={"title": "t"}
    )
    created, was_created = db.request_investigation(
        incident["id"], request_key="analyst:retry-0003"
    )
    assert was_created and created["revision"] == 2


def test_in_flight_guard_keeps_idempotent_replay_of_the_same_key(db: Database):
    incident, _ = ingest(db, artifact(db))
    db.save_report(
        incident["id"], revision=1, status="ready", content={}, ticket_draft={"title": "t"}
    )
    first, created = db.request_investigation(incident["id"], request_key="analyst:retry-0001")
    again, created_again = db.request_investigation(
        incident["id"], request_key="analyst:retry-0001"
    )
    assert created and not created_again and again["id"] == first["id"]


def test_missing_artifact_file_is_reported_as_missing_not_corrupt(db: Database):
    """A worker without the shared volume must see the real cause."""
    artifact_id = artifact(db)
    for path in (db.artifact_root / "objects").iterdir():
        path.unlink()
    with pytest.raises(ArtifactUnavailable, match="missing"):
        db.resolve_artifact(artifact_id)


def test_postgres_engine_options_keep_url_options_and_add_timeouts():
    """Bounded connect and statement time, without clobbering a search_path option."""
    from fabguard.storage import _engine_options

    plain = _engine_options("postgresql+psycopg://u:p@db/fabguard")
    args = plain["connect_args"]
    assert args["connect_timeout"] == 5
    assert "statement_timeout=30000" in args["options"]
    assert "idle_in_transaction_session_timeout=60000" in args["options"]
    assert plain["pool_pre_ping"] and plain["pool_timeout"] == 30 and plain["pool_recycle"] == 1800

    scoped = _engine_options("postgresql+psycopg://u:p@db/fabguard?options=-csearch_path%3Dtest")
    assert scoped["connect_args"]["options"].startswith("-csearch_path=test ")
    assert _engine_options("sqlite:///x.db") == {"pool_pre_ping": True}


def test_dead_lettering_in_fail_event_fails_the_revision_and_incident_atomically(db: Database):
    """A delivery that goes dead must never leave its revision running (stuck incident)."""
    incident, _ = ingest(db, artifact(db))
    event = db.claim_event("worker-a", max_attempts=1)
    assert event is not None
    db.mark_investigation_running(db.get_investigation_revision(incident["id"], 1)["id"])

    assert db.fail_event(event.id, "worker-a", "boom", max_attempts=1) == "dead"

    assert db.get_investigation_revision(incident["id"], 1)["status"] == "failed"
    assert db.get_incident(incident["id"])["state"] == "failed"
    # The incident is not stuck: a new revision may be requested.
    revision, created = db.request_investigation(incident["id"], request_key="retry:00000001")
    assert created is True and revision["revision"] == 2


def test_renewing_a_lease_extends_it_only_for_its_owner(db: Database):
    ingest(db, artifact(db))
    event = db.claim_event("worker-a", lease_seconds=10)
    assert event is not None

    def expiry() -> object:
        with db.engine.connect() as conn:
            return conn.execute(select(event_deliveries.c.lease_expires_at)).scalar_one()

    before = expiry()
    assert db.renew_lease(event.id, "worker-a", lease_seconds=600) is True
    assert expiry() > before
    assert db.renew_lease(event.id, "worker-b", lease_seconds=600) is False
    expire_lease(db, event.id)
    # An expired lease may already belong to another worker; it is never silently revived.
    assert db.renew_lease(event.id, "worker-a", lease_seconds=600) is False

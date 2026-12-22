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
    NotFound,
    StaleRevision,
    StorageError,
    artifact_references,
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
    db.save_report(
        incident["id"],
        revision=2,
        status="ready",
        content={"observations": ["new"]},
        ticket_draft={"title": "Inspect again"},
    )
    db.request_investigation(incident["id"], request_key="revision:0003")
    with pytest.raises(StaleRevision):
        db.approve_ticket(
            incident["id"],
            report_revision=2,
            reviewer_id="operator-2",
            action="create_internal_ticket",
            idempotency_key="approval:0002",
        )


def test_a_second_reviewers_key_gets_the_same_answer_after_a_newer_revision(db: Database):
    """Only the first approval's key is stored, so the answer must not depend on a stored key."""
    incident, _ = ingest(db, artifact(db))
    db.save_report(
        incident["id"],
        revision=1,
        status="ready",
        content={"observations": [], "guidance": []},
        ticket_draft={"title": "Inspect"},
    )
    request = dict(report_revision=1, action="create_internal_ticket")
    first, _ = db.approve_ticket(
        incident["id"], reviewer_id="operator-1", idempotency_key="approval:0001", **request
    )
    second, second_created = db.approve_ticket(
        incident["id"], reviewer_id="operator-2", idempotency_key="approval:0002", **request
    )
    db.request_investigation(incident["id"], request_key="revision:0002")

    replay, replay_created = db.approve_ticket(
        incident["id"], reviewer_id="operator-2", idempotency_key="approval:0002", **request
    )

    assert second_created is False and replay_created is False
    assert second["id"] == replay["id"] == first["id"]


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


def _register(db: Database, content: bytes, key: str, **kwargs) -> str:
    source = db.artifact_root / f"{key.replace(':', '-')}.bin"
    source.write_bytes(content)
    return db.register_artifact(
        artifact_key=key, path=source, sha256=hashlib.sha256(content).hexdigest(), **kwargs
    )


def _corrupt_stored_object(db: Database, content: bytes) -> None:
    stored = db.artifact_root / "objects" / hashlib.sha256(content).hexdigest()
    stored.chmod(0o644)  # registration leaves the object read-only
    stored.write_bytes(b"corrupted")


def test_register_artifact_rejects_content_that_differs_from_the_declared_sha256(db: Database):
    source = db.artifact_root / "actual.bin"
    source.write_bytes(b"actual")
    with pytest.raises(ValueError, match="does not match its declared sha256"):
        db.register_artifact(
            artifact_key="artifact:wrong-hash",
            path=source,
            sha256=hashlib.sha256(b"declared").hexdigest(),
        )
    assert not (db.artifact_root / "objects").exists()


def test_register_artifact_detects_a_corrupted_stored_object(db: Database):
    _register(db, b"original", "artifact:first")
    _corrupt_stored_object(db, b"original")
    with pytest.raises(StorageError, match="content-addressed artifact is corrupted"):
        _register(db, b"original", "artifact:second")


def test_resolve_artifact_detects_a_corrupted_stored_object(db: Database):
    artifact_id = _register(db, b"original", "artifact:corrupt")
    _corrupt_stored_object(db, b"original")
    with pytest.raises(StorageError, match="failed integrity verification"):
        db.resolve_artifact(artifact_id)


def test_resolve_artifact_rejects_a_stored_path_outside_the_root(db: Database):
    artifact_id = _register(db, b"original", "artifact:moved")
    outside = db.artifact_root.parent / "outside.bin"
    outside.write_bytes(b"original")  # same content, so only the path check can refuse it
    with db.engine.begin() as conn:
        conn.execute(
            update(artifact_references)
            .where(artifact_references.c.id == artifact_id)
            .values(relative_path="../outside.bin")
        )
    with pytest.raises(StorageError, match="escapes configured root"):
        db.resolve_artifact(artifact_id)


def test_incident_owned_artifact_resolves_only_for_its_incident(db: Database):
    first, _ = ingest(db, artifact(db), key="event:00000001")
    second, _ = ingest(db, first["evidence_artifact_id"], key="event:00000002")
    owned = _register(db, b"owned", "artifact:owned", owner_incident_id=first["id"])

    assert db.resolve_artifact(owned, incident_id=first["id"]).read_bytes() == b"owned"
    with pytest.raises(NotFound):
        db.resolve_artifact(owned, incident_id=second["id"])
    with pytest.raises(NotFound):
        db.resolve_artifact(owned)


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


def test_a_failed_revision_says_why_and_a_healthy_one_says_nothing(db: Database):
    """The reason must reach the reader of the incident, not only the worker's log."""
    incident, _ = ingest(db, artifact(db))
    assert db.get_incident(incident["id"])["investigations"][0]["failure_reason"] is None
    event = db.claim_event("worker-a", max_attempts=1)
    assert event is not None
    db.mark_investigation_running(db.get_investigation_revision(incident["id"], 1)["id"])
    error = (
        "artifact model version does not match the incident envelope\n"
        "[SQL: SELECT secret FROM somewhere]\n" + "x" * 2000
    )
    assert db.fail_event(event.id, "worker-a", error, max_attempts=1) == "dead"

    first = db.get_incident(incident["id"])["investigations"][0]
    assert first["status"] == "failed"
    # First line only, so a statement a driver appends on later lines never leaves the database.
    assert first["failure_reason"] == "artifact model version does not match the incident envelope"

    db.request_investigation(incident["id"], request_key="retry:00000001")
    first, second = db.get_incident(incident["id"])["investigations"]
    assert first["failure_reason"] and second["failure_reason"] is None


def test_a_long_failure_reason_is_cut_short(db: Database):
    incident, _ = ingest(db, artifact(db))
    event = db.claim_event("worker-a", max_attempts=1)
    assert event is not None
    db.mark_investigation_running(db.get_investigation_revision(incident["id"], 1)["id"])
    assert db.fail_event(event.id, "worker-a", "y" * 5000, max_attempts=1) == "dead"
    reason = db.get_incident(incident["id"])["investigations"][0]["failure_reason"]
    assert len(reason) == 300 and reason.endswith("...")


def save_ready_report(db: Database, incident_id: str) -> None:
    db.save_report(
        incident_id,
        revision=1,
        status="ready",
        content={"summary": "outer race wear"},
        ticket_draft={"title": "Inspect bearing"},
    )


def test_expired_lease_at_the_attempt_limit_keeps_a_report_that_was_already_saved(db: Database):
    """Killed between save_report and finish_event: the work is done, so nothing may fail."""
    incident, _ = ingest(db, artifact(db))
    event = None
    for _ in range(3):
        event = db.claim_event("worker-a", max_attempts=3)
        assert event is not None
        db.mark_investigation_running(db.get_investigation_revision(incident["id"], 1)["id"])
        expire_lease(db, event.id)
    # The third attempt saved its report, then the worker died before finish_event.
    save_ready_report(db, incident["id"])
    expire_lease(db, event.id)

    assert db.claim_event("worker-b", max_attempts=3) is None

    with db.engine.connect() as conn:
        row = conn.execute(select(event_deliveries)).mappings().one()
    assert row["status"] == "completed" and row["lease_owner"] is None
    assert db.get_investigation_revision(incident["id"], 1)["status"] == "completed"
    current = db.get_incident(incident["id"])
    assert current["state"] == "review" and len(current["reports"]) == 1
    assert [i["id"] for i in db.list_incidents(state="review")] == [incident["id"]]


def test_failing_or_releasing_a_delivery_never_fails_a_completed_revision(db: Database):
    """finish_event can fail after the report is saved; the dead-letter paths must not undo it."""
    first, _ = ingest(db, artifact(db))
    event = db.claim_event("worker-a", max_attempts=1)
    assert event is not None
    save_ready_report(db, first["id"])
    assert db.fail_event(event.id, "worker-a", "boom", max_attempts=1) == "completed"
    assert db.get_incident(first["id"])["state"] == "review"

    second, _ = ingest(db, first["evidence_artifact_id"], "event:00000002")
    event = db.claim_event("worker-a", max_attempts=1)
    assert event is not None and event.incident_id == second["id"]
    save_ready_report(db, second["id"])
    outcome = db.release_event_for_infrastructure(
        event.id, "worker-a", "database went away", max_releases=1
    )
    assert outcome == "completed"
    assert db.get_incident(second["id"])["state"] == "review"

    with db.engine.connect() as conn:
        statuses = {row["status"] for row in conn.execute(select(event_deliveries)).mappings()}
    assert statuses == {"completed"}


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


def test_infrastructure_releases_refund_the_attempt_but_are_capped(db: Database):
    """A payload that makes the provider fail every time must end somewhere a reviewer can see."""
    incident, _ = ingest(db, artifact(db))
    outcomes = []
    for _ in range(3):
        event = db.claim_event("worker-a")
        assert event is not None
        outcomes.append(
            db.release_event_for_infrastructure(
                event.id, "worker-a", "provider returned HTTP 503", max_releases=3
            )
        )
        with db.engine.connect() as conn:
            row = conn.execute(select(event_deliveries)).mappings().one()
        assert row["attempts"] == 0 or outcomes[-1] == "dead"
    assert outcomes == ["released", "released", "dead"]
    assert row["status"] == "dead"
    assert row["infrastructure_releases"] == 3
    assert "3 infrastructure errors" in row["last_error"]
    assert "provider returned HTTP 503" in row["last_error"]
    assert db.get_investigation_revision(incident["id"], 1)["status"] == "failed"
    assert db.get_incident(incident["id"])["state"] == "failed"
    assert db.claim_event("worker-b") is None


def test_contention_and_shutdown_releases_do_not_count_toward_the_infrastructure_cap(
    db: Database,
):
    ingest(db, artifact(db))
    for _ in range(4):
        event = db.claim_event("worker-a")
        assert event is not None
        db.release_event(event.id, "worker-a", "incident is locked")
    event = db.claim_event("worker-a")
    assert event is not None
    assert (
        db.release_event_for_infrastructure(event.id, "worker-a", "outage", max_releases=2)
        == "released"
    )


def test_infrastructure_release_by_a_worker_that_lost_the_lease_is_refused(db: Database):
    from fabguard.storage import LeaseLost

    ingest(db, artifact(db))
    event = db.claim_event("worker-a")
    assert event is not None
    with pytest.raises(LeaseLost):
        db.release_event_for_infrastructure(event.id, "worker-b", "outage", max_releases=2)


def test_a_release_by_a_worker_that_lost_the_lease_is_refused(db: Database):
    """It would hand another worker's delivery back to the queue and refund its attempt."""
    from fabguard.storage import LeaseLost

    ingest(db, artifact(db))
    event = db.claim_event("worker-a")
    assert event is not None
    with pytest.raises(LeaseLost):
        db.release_event(event.id, "worker-b", "incident is locked")
    assert db.claim_event("worker-c") is None  # still worker-a's
    db.release_event(event.id, "worker-a", "incident is locked")


def test_save_report_replay_is_idempotent_and_a_changed_revision_is_refused(db: Database):
    incident, _ = ingest(db, artifact(db))
    content = {"observations": ["a"]}
    draft = {"title": "Inspect"}
    db.save_report(incident["id"], revision=1, status="ready", content=content, ticket_draft=draft)

    # The same content again is a replay (a retried worker), not a second revision.
    db.save_report(incident["id"], revision=1, status="ready", content=content, ticket_draft=draft)
    assert len(db.get_incident(incident["id"])["reports"]) == 1

    for changed in (
        dict(status="ready", content={"observations": ["b"]}, ticket_draft=draft),
        dict(status="ready", content=content, ticket_draft={"title": "Other"}),
        dict(status="insufficient_evidence", content=content, ticket_draft=None),
    ):
        with pytest.raises(Conflict, match="immutable"):
            db.save_report(incident["id"], revision=1, **changed)
    report = db.get_incident(incident["id"])["reports"][0]
    assert report["content"] == content and report["ticket_draft"] == draft


def _race(db: Database, statement_prefix: str, winner):
    """Run ``winner`` once, just before ``db`` first executes a statement starting with the prefix.

    It stands in for a concurrent request that gets to the unique key first, which the row locks
    make hard to hit by timing alone. ``winner`` uses its own connection, so it commits first.
    """
    from sqlalchemy import event

    fired = []

    @event.listens_for(db.engine, "before_cursor_execute")
    def hook(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith(statement_prefix) and not fired:
            fired.append(True)
            winner()

    return fired


def _second_handle(db: Database) -> Database:
    return Database(str(db.engine.url), artifact_root=db.artifact_root)


def test_request_investigation_race_on_one_key_returns_the_winners_revision(db: Database):
    incident, _ = ingest(db, artifact(db))
    db.save_report(
        incident["id"], revision=1, status="insufficient_evidence", content={}, ticket_draft=None
    )
    other = _second_handle(db)
    winners = []
    fired = _race(
        db,
        "INSERT INTO investigation_revisions",
        lambda: winners.append(
            other.request_investigation(incident["id"], request_key="race:key-0001")
        ),
    )
    investigation, created = db.request_investigation(incident["id"], request_key="race:key-0001")
    assert fired and winners[0][1] is True
    assert created is False and investigation["id"] == winners[0][0]["id"]
    assert [r["revision"] for r in db.get_incident(incident["id"])["investigations"]] == [1, 2]


def test_request_investigation_race_on_a_key_owned_by_another_incident_is_a_conflict(
    db: Database,
):
    first, _ = ingest(db, artifact(db), key="event:00000001")
    second, _ = ingest(db, artifact(db), key="event:00000002")
    for incident in (first, second):
        db.save_report(
            incident["id"],
            revision=1,
            status="insufficient_evidence",
            content={},
            ticket_draft=None,
        )
    other = _second_handle(db)
    _race(
        db,
        "INSERT INTO investigation_revisions",
        lambda: other.request_investigation(first["id"], request_key="race:key-0002"),
    )
    with pytest.raises(Conflict, match="another incident"):
        db.request_investigation(second["id"], request_key="race:key-0002")


def _approvable(db: Database) -> dict:
    incident, _ = ingest(db, artifact(db))
    db.save_report(
        incident["id"], revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    return incident


def _approve(db: Database, incident_id: str, *, reviewer: str, key: str):
    return db.approve_ticket(
        incident_id,
        report_revision=1,
        reviewer_id=reviewer,
        action="create_internal_ticket",
        idempotency_key=key,
    )


def test_approval_race_on_one_key_returns_the_winners_ticket(db: Database):
    incident = _approvable(db)
    other = _second_handle(db)
    winners = []
    fired = _race(
        db,
        "INSERT INTO approvals",
        lambda: winners.append(
            _approve(other, incident["id"], reviewer="op-1", key="approval:race1")
        ),
    )
    ticket, created = _approve(db, incident["id"], reviewer="op-1", key="approval:race1")
    assert fired and created is False and ticket["id"] == winners[0][0]["id"]
    assert len(db.get_incident(incident["id"])["tickets"]) == 1


def test_approval_race_with_another_reviewers_use_of_the_key_is_a_conflict(db: Database):
    incident = _approvable(db)
    other = _second_handle(db)
    _race(
        db,
        "INSERT INTO approvals",
        lambda: _approve(other, incident["id"], reviewer="op-2", key="approval:race2"),
    )
    with pytest.raises(Conflict, match="already used"):
        _approve(db, incident["id"], reviewer="op-1", key="approval:race2")
    assert len(db.get_incident(incident["id"])["tickets"]) == 1


def test_approval_race_on_the_same_revision_with_another_key_is_a_conflict(db: Database):
    incident = _approvable(db)
    other = _second_handle(db)
    _race(
        db,
        "INSERT INTO approvals",
        lambda: _approve(other, incident["id"], reviewer="op-2", key="approval:race3a"),
    )
    with pytest.raises(Conflict):
        _approve(db, incident["id"], reviewer="op-1", key="approval:race3b")
    assert len(db.get_incident(incident["id"])["tickets"]) == 1


# --- keys the server derives are not available to callers ------------------------------------


def _derived(prefix: str, key: str) -> str:
    return f"{prefix}:{hashlib.sha256(key.encode()).hexdigest()}"


def test_callers_cannot_claim_a_key_the_server_derives_for_another_role(db: Database):
    """Delivery keys, request keys and the keys derived from them share unique columns.

    A caller who passed the derived value as its own key would make the other role's first
    request fail forever, so those prefixes are refused as caller input.
    """
    incident, _ = ingest(db, artifact(db), key="event:00000001")
    db.save_report(
        incident["id"], revision=1, status="insufficient_evidence", content={}, ticket_draft=None
    )
    with pytest.raises(ValueError, match="reserved"):
        db.request_investigation(incident["id"], request_key=_derived("event", "evt-key-9999"))
    with pytest.raises(ValueError, match="reserved"):
        ingest(db, artifact(db), key=_derived("investigation", "retry:00000001"))
    # Every other key, including an ``event:`` delivery key, is still the caller's to choose.
    ingest(db, artifact(db), key="event:evt-key-9999")
    db.request_investigation(incident["id"], request_key="investigation:00000001")


def test_a_key_that_already_collides_with_a_derived_key_is_a_conflict_not_a_server_error(
    db: Database,
):
    """Rows written before the reservation may hold such a key: report 409, never a bare error."""
    first, _ = ingest(db, artifact(db), key="event:00000001")
    from fabguard.storage import investigation_revisions

    with db.engine.begin() as conn:
        conn.execute(
            investigation_revisions.insert().values(
                id="00000000-0000-4000-8000-000000000001",
                incident_id=first["id"],
                revision=2,
                request_key=_derived("event", "evt-key-9999"),
                thread_id=first["id"],
                checkpoint_namespace="revision:2",
                status="completed",
                graph_version="g1",
                prompt_version="p1",
                model_version="m1",
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
    with pytest.raises(Conflict, match="delivery key"):
        ingest(db, artifact(db), key="evt-key-9999")

    db.save_report(first["id"], revision=1, status="ready", content={}, ticket_draft={"t": 1})
    db.save_report(first["id"], revision=2, status="ready", content={}, ticket_draft={"t": 1})
    now = utcnow()
    with db.engine.begin() as conn:
        conn.execute(
            event_deliveries.insert().values(
                id="00000000-0000-4000-8000-000000000002",
                delivery_key=_derived("investigation", "retry:00000001"),
                incident_id=first["id"],
                investigation_revision=2,
                payload_hash="x",
                status="completed",
                attempts=0,
                created_at=now,
                updated_at=now,
            )
        )
    with pytest.raises(Conflict, match="request key"):
        db.request_investigation(first["id"], request_key="retry:00000001")


def test_a_duplicate_event_returns_the_same_incident_shape_as_the_first_call(db: Database):
    artifact_id = artifact(db)
    first, created = ingest(db, artifact_id)
    again, duplicate_created = ingest(db, artifact_id)
    assert created is True and duplicate_created is False
    assert set(again) == set(first)
    assert {"reports", "investigations", "tickets"} <= set(again)


# --- checks that used to have no test ---------------------------------------------------------


def test_only_the_lease_owner_can_finish_an_event(db: Database):
    from fabguard.storage import LeaseLost

    ingest(db, artifact(db))
    event = db.claim_event("worker-a", lease_seconds=60)
    assert event is not None
    with pytest.raises(LeaseLost):
        db.finish_event(event.id, "worker-b")
    with db.engine.connect() as conn:
        assert conn.execute(select(event_deliveries.c.status)).scalar_one() == "leased"
    db.finish_event(event.id, "worker-a")
    with db.engine.connect() as conn:
        assert conn.execute(select(event_deliveries.c.status)).scalar_one() == "completed"


def test_the_owner_cannot_finish_an_event_after_its_lease_expired(db: Database):
    """Past the lease another worker may have claimed the event, so finishing it is refused."""
    from fabguard.storage import LeaseLost

    ingest(db, artifact(db))
    event = db.claim_event("worker-a", lease_seconds=60)
    assert event is not None
    expire_lease(db, event.id)
    with pytest.raises(LeaseLost):
        db.finish_event(event.id, "worker-a")
    with db.engine.connect() as conn:
        assert conn.execute(select(event_deliveries.c.status)).scalar_one() == "leased"


def test_an_approval_key_cannot_be_reused_for_another_revision_or_incident(db: Database):
    first = _approvable(db)
    _approve(db, first["id"], reviewer="op-1", key="approval:reuse-0001")

    other, _ = ingest(db, artifact(db), key="event:00000002")
    db.save_report(
        other["id"], revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    with pytest.raises(Conflict, match="already used for another approval"):
        _approve(db, other["id"], reviewer="op-1", key="approval:reuse-0001")

    db.request_investigation(first["id"], request_key="retry:00000001")
    db.save_report(
        first["id"], revision=2, status="ready", content={"n": 2}, ticket_draft={"title": "Again"}
    )
    with pytest.raises(Conflict, match="already used for another approval"):
        db.approve_ticket(
            first["id"],
            report_revision=2,
            reviewer_id="op-1",
            action="create_internal_ticket",
            idempotency_key="approval:reuse-0001",
        )
    assert len(db.get_incident(first["id"])["tickets"]) == 1
    assert db.get_incident(other["id"])["tickets"] == []


def test_a_report_for_an_older_revision_does_not_move_the_incident_state(db: Database):
    from fabguard.storage import investigation_revisions

    incident, _ = ingest(db, artifact(db))
    # Revision 2 exists while revision 1 is still open. The in-flight guard prevents that through
    # the API, so the row is inserted directly to exercise the rule on its own.
    now = utcnow()
    with db.engine.begin() as conn:
        conn.execute(
            investigation_revisions.insert().values(
                id="00000000-0000-4000-8000-000000000003",
                incident_id=incident["id"],
                revision=2,
                request_key="retry:00000001",
                thread_id=incident["id"],
                checkpoint_namespace="revision:2",
                status="pending",
                graph_version="g1",
                prompt_version="p1",
                model_version="m1",
                created_at=now,
                updated_at=now,
            )
        )
    db.save_report(incident["id"], revision=1, status="ready", content={}, ticket_draft={"t": 1})
    assert db.get_incident(incident["id"])["state"] == "pending"
    db.save_report(
        incident["id"], revision=2, status="ready", content={"n": 2}, ticket_draft={"t": 2}
    )
    assert db.get_incident(incident["id"])["state"] == "review"


def test_a_dead_lettered_revision_cannot_be_revived_by_a_late_report(db: Database):
    from fabguard.storage import LeaseLost

    incident, _ = ingest(db, artifact(db))
    event = db.claim_event("worker-a", max_attempts=1)
    assert event is not None
    db.mark_investigation_running(db.get_investigation_revision(incident["id"], 1)["id"])
    assert db.fail_event(event.id, "worker-a", "boom", max_attempts=1) == "dead"

    with pytest.raises(LeaseLost):
        db.save_report(
            incident["id"], revision=1, status="ready", content={}, ticket_draft={"t": 1}
        )
    assert db.get_investigation_revision(incident["id"], 1)["status"] == "failed"
    after = db.get_incident(incident["id"])
    assert after["state"] == "failed" and after["reports"] == []

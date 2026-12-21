"""Operability: probes, Prometheus metrics, structured logs and graceful shutdown."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from fabguard.api import Principal, create_app
from fabguard.config import ConfigurationError, RuntimeSettings
from fabguard.observability import (
    APPROVAL_RESULTS,
    EVENT_RESULTS,
    INVESTIGATION_OUTCOMES,
    ApiMetrics,
    Heartbeat,
    WorkerMetrics,
    configure_logging,
    resolve_request_id,
    start_worker_http_server,
)
from fabguard.storage import Database
from fabguard.worker import (
    InvestigationWorker,
    ShutdownSignal,
    install_signal_handlers,
    run_loop,
)

TOKENS = {
    "producer": "producer-token-0123456789",
    "analyst": "analyst-token-0123456789",
    "reviewer": "reviewer-token-0123456789",
}


def build(tmp_path: Path):
    db = Database(f"sqlite:///{tmp_path / 'obs.db'}", artifact_root=tmp_path / "artifacts")
    db.artifact_root.mkdir()
    db.create_schema_for_tests()
    evidence = db.artifact_root / "evidence.bin"
    evidence.write_bytes(b"evidence")
    artifact_id = db.register_artifact(
        artifact_key="evidence:obs", path=evidence, sha256=hashlib.sha256(b"evidence").hexdigest()
    )
    app = create_app(
        db,
        api_keys={
            TOKENS["producer"]: Principal("replay", frozenset({"producer"})),
            TOKENS["analyst"]: Principal("analyst", frozenset({"analyst"})),
            TOKENS["reviewer"]: Principal("reviewer-1", frozenset({"reviewer"})),
        },
    )
    return TestClient(app), app, db, artifact_id


@pytest.fixture
def stack(tmp_path):
    return build(tmp_path)


def bearer(role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS[role]}"}


def event_body(artifact_id: str, score: float = 0.9) -> dict:
    return {
        "evidence_artifact_id": artifact_id,
        "prediction": {
            "score": score,
            "threshold": 0.5,
            "decision": "abnormal",
            "evaluation_scope": "held-out bearing",
        },
        "evidence_version": "ev1",
        "model_version": "m1",
        "graph_version": "g1",
        "prompt_version": "p1",
    }


def post_event(client, artifact_id, key="event:obs-0001", **kwargs):
    return client.post(
        "/v1/events",
        json=event_body(artifact_id, **kwargs),
        headers={**bearer("producer"), "Idempotency-Key": key},
    )


def sample(client_or_registry, name: str, **labels: str) -> float:
    """Value of one series, 0.0 when it does not exist."""

    text = (
        client_or_registry.get("/metrics").text
        if isinstance(client_or_registry, TestClient)
        else client_or_registry
    )
    for family in text_string_to_metric_families(text):
        for series in family.samples:
            if series.name == name and series.labels == labels:
                return series.value
    return 0.0


# ------------------------------------------------------------------------------ probes


def test_livez_touches_no_database(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'never.db'}", artifact_root=tmp_path)
    # No schema at all: readiness would fail, liveness must not care.
    client = TestClient(create_app(db, api_keys={}))
    response = client.get("/livez")
    assert response.status_code == 200 and response.json() == {"status": "alive"}


def test_readyz_and_health_alias_agree(stack):
    client, *_ = stack
    for path in ("/readyz", "/health"):
        response = client.get(path)
        assert response.status_code == 200 and response.json() == {"status": "ready"}


def test_readyz_is_a_plain_503_not_a_stack_trace_when_database_is_down(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'empty.db'}", artifact_root=tmp_path)
    client = TestClient(create_app(db, api_keys={}), raise_server_exceptions=False)
    for path in ("/readyz", "/health"):
        response = client.get(path)
        assert response.status_code == 503
        assert response.json() == {"detail": "runtime database unavailable"}
        assert "Traceback" not in response.text and "sqlite" not in response.text.lower()
    assert client.get("/livez").status_code == 200


def test_hung_database_gives_503_and_a_complete_scrape_within_deadlines(tmp_path):
    """A database that accepts connections but never answers must not hang probes."""

    import threading

    db = Database(f"sqlite:///{tmp_path / 'hang.db'}", artifact_root=tmp_path)
    db.create_schema_for_tests()
    release = threading.Event()

    def stuck_connect(*args, **kwargs):
        release.wait(30)
        raise RuntimeError("released")

    db.engine.connect = stuck_connect  # type: ignore[method-assign]
    client = TestClient(create_app(db, api_keys={}, readiness_timeout_seconds=0.3))
    try:
        started = time.monotonic()
        response = client.get("/readyz")
        assert response.status_code == 503
        assert response.json() == {"detail": "runtime database unavailable"}
        assert time.monotonic() - started < 5
        started = time.monotonic()
        scrape = client.get("/metrics")
        assert scrape.status_code == 200 and "fabguard_http_requests_total" in scrape.text
        assert "fabguard_deliveries_pending " not in scrape.text
        assert time.monotonic() - started < 6
        assert client.get("/livez").status_code == 200
    finally:
        release.set()


def test_bounded_call_does_not_accumulate_stuck_threads():
    import threading

    from fabguard.observability import BoundedCall, DeadlineExceeded

    gate = threading.Event()
    call = BoundedCall(0.05, max_stuck=2)
    for _ in range(2):
        with pytest.raises(DeadlineExceeded):
            call(lambda: gate.wait(10))
    started = time.monotonic()
    with pytest.raises(DeadlineExceeded, match="still blocked"):
        call(lambda: 1)
    assert time.monotonic() - started < 0.04  # failed fast, no third thread
    gate.set()
    time.sleep(0.1)
    assert call(lambda: 7) == 7


def test_probes_need_no_credentials(stack):
    client, *_ = stack
    for path in ("/livez", "/readyz", "/health", "/metrics"):
        assert client.get(path).status_code == 200


# ------------------------------------------------------------------------------ metrics


def test_metrics_exposition_format_and_no_secrets(stack):
    client, _, _, artifact_id = stack
    post_event(client, artifact_id)
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    for token in TOKENS.values():
        assert token not in response.text
    names = {family.name for family in text_string_to_metric_families(response.text)}
    assert {
        "fabguard_http_requests",
        "fabguard_http_request_duration_seconds",
        "fabguard_events_ingested",
        "fabguard_approvals",
        "fabguard_deliveries_pending",
    } <= names
    # The API process must not advertise worker-only series.
    assert not any("investigation" in name for name in names)


def test_http_metrics_use_route_templates_and_skip_metrics_endpoint(stack):
    client, _, _, artifact_id = stack
    incident_id = post_event(client, artifact_id).json()["incident"]["id"]
    other_id = "00000000-0000-4000-8000-000000000001"
    for identifier in (incident_id, other_id):
        client.get(f"/v1/incidents/{identifier}", headers=bearer("analyst"))
    client.get("/no/such/path/with/123")
    client.request("BREW", "/livez")
    client.get("/metrics")
    client.get("/metrics")
    text = client.get("/metrics").text
    template = "/v1/incidents/{incident_id}"
    assert (
        sample(text, "fabguard_http_requests_total", method="GET", route=template, status="200")
        == 1
    )
    assert (
        sample(text, "fabguard_http_requests_total", method="GET", route=template, status="404")
        == 1
    )
    assert (
        sample(
            text, "fabguard_http_requests_total", method="POST", route="/v1/events", status="201"
        )
        == 1
    )
    assert (
        sample(text, "fabguard_http_requests_total", method="GET", route="unmatched", status="404")
        == 1
    )
    assert (
        sample(text, "fabguard_http_requests_total", method="OTHER", route="/livez", status="405")
        == 1
    )
    assert (
        sample(text, "fabguard_http_request_duration_seconds_count", method="GET", route=template)
        == 2
    )
    assert incident_id not in text and "no/such" not in text
    assert 'route="/metrics"' not in text


def test_unhandled_error_is_counted_as_500_with_request_id(tmp_path):
    client, app, *_ = build(tmp_path)

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/boom", headers={"X-Request-ID": "trace-me-1"})
    assert response.status_code == 500
    assert response.headers["x-request-id"] == "trace-me-1"
    assert response.json() == {"detail": "internal server error"}
    assert (
        sample(client, "fabguard_http_requests_total", method="GET", route="/boom", status="500")
        == 1
    )


def test_event_counter_distinguishes_every_outcome(stack):
    client, _, _, artifact_id = stack
    assert post_event(client, artifact_id).status_code == 201
    assert post_event(client, artifact_id).status_code == 200  # same key, same payload
    assert post_event(client, artifact_id, score=0.8).status_code == 409  # same key, new payload
    unknown = "art_" + "0" * 32
    missing = client.post(
        "/v1/events",
        json=event_body(unknown),
        headers={**bearer("producer"), "Idempotency-Key": "event:obs-0002"},
    )
    assert missing.status_code == 404
    bad_key = client.post(
        "/v1/events",
        json=event_body(artifact_id),
        headers={**bearer("producer"), "Idempotency-Key": "short"},
    )
    assert bad_key.status_code == 422
    # Authentication and schema failures never reach the domain counter.
    client.post("/v1/events", json={}, headers={"Idempotency-Key": "event:obs-0003"})
    text = client.get("/metrics").text
    expected = {"created": 1, "duplicate": 1, "conflict": 1, "not_found": 1, "rejected": 1}
    assert set(expected) == set(EVENT_RESULTS)
    for result, count in expected.items():
        assert sample(text, "fabguard_events_ingested_total", result=result) == count, result


def test_approval_counter_distinguishes_every_outcome(stack):
    client, _, db, artifact_id = stack
    incident_id = post_event(client, artifact_id).json()["incident"]["id"]
    db.save_report(
        incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    investigation, _ = db.request_investigation(incident_id, request_key="obs:revision2")
    db.save_report(
        incident_id, revision=2, status="insufficient_evidence", content={}, ticket_draft=None
    )
    url = f"/v1/incidents/{incident_id}/approve"

    def approve(revision, key, incident=url):
        return client.post(
            incident,
            json={"report_revision": revision, "action": "create_internal_ticket"},
            headers={**bearer("reviewer"), "Idempotency-Key": key},
        )

    assert investigation["revision"] == 2
    assert approve(1, "approve:obs-0001").status_code == 409  # stale: revision 2 is latest
    assert approve(2, "approve:obs-0002").status_code == 409  # latest has no ticket draft
    other = "/v1/incidents/00000000-0000-4000-8000-000000000001/approve"
    assert approve(2, "approve:obs-0003", other).status_code == 404
    assert approve(2, "bad", url).status_code == 422
    text = client.get("/metrics").text
    assert sample(text, "fabguard_approvals_total", result="stale_revision") == 1
    assert sample(text, "fabguard_approvals_total", result="conflict") == 1
    assert sample(text, "fabguard_approvals_total", result="not_found") == 1
    assert sample(text, "fabguard_approvals_total", result="rejected") == 1
    assert sample(text, "fabguard_approvals_total", result="created") == 0
    assert set(APPROVAL_RESULTS) == {
        "created",
        "duplicate",
        "stale_revision",
        "conflict",
        "not_found",
        "rejected",
    }


def test_approval_created_and_duplicate_are_counted(stack):
    client, _, db, artifact_id = stack
    incident_id = post_event(client, artifact_id).json()["incident"]["id"]
    db.save_report(
        incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    for _ in range(2):
        response = client.post(
            f"/v1/incidents/{incident_id}/approve",
            json={"report_revision": 1, "action": "create_internal_ticket"},
            headers={**bearer("reviewer"), "Idempotency-Key": "approve:obs-0001"},
        )
        assert response.status_code == 200
    text = client.get("/metrics").text
    assert sample(text, "fabguard_approvals_total", result="created") == 1
    assert sample(text, "fabguard_approvals_total", result="duplicate") == 1


def test_pending_deliveries_gauge_follows_the_queue(stack):
    client, _, db, artifact_id = stack
    assert sample(client, "fabguard_deliveries_pending") == 0
    post_event(client, artifact_id)
    assert sample(client, "fabguard_deliveries_pending") == 1
    claimed = db.claim_event("gauge-worker", lease_seconds=60)
    assert claimed is not None
    assert sample(client, "fabguard_deliveries_pending") == 0  # live lease: not claimable
    db.release_event(claimed.id, "gauge-worker", "test")
    assert sample(client, "fabguard_deliveries_pending") == 1


def test_metrics_survive_a_database_outage(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'empty.db'}", artifact_root=tmp_path)
    client = TestClient(create_app(db, api_keys={}))
    response = client.get("/metrics")
    assert response.status_code == 200
    assert "fabguard_http_requests_total" in response.text
    assert "fabguard_deliveries_pending " not in response.text  # sample omitted, scrape intact


def test_metric_registries_are_isolated_per_app(tmp_path):
    first, *_ = build(tmp_path / "a") if (tmp_path / "a").mkdir() is None else (None,)
    second, *_ = build(tmp_path / "b") if (tmp_path / "b").mkdir() is None else (None,)
    first.get("/livez")
    assert (
        sample(first, "fabguard_http_requests_total", method="GET", route="/livez", status="200")
        == 1
    )
    assert (
        sample(second, "fabguard_http_requests_total", method="GET", route="/livez", status="200")
        == 0
    )


# ------------------------------------------------------------------------------ request ids


def test_request_id_is_generated_honoured_and_sanitised(stack):
    client, *_ = stack
    generated = client.get("/livez").headers["x-request-id"]
    assert len(generated) == 32 and int(generated, 16) >= 0
    assert (
        client.get("/livez", headers={"X-Request-ID": "abc-123"}).headers["x-request-id"]
        == "abc-123"
    )
    hostile = client.get("/livez", headers={"X-Request-ID": 'x"}\nINJECT'})
    assert hostile.headers["x-request-id"] != 'x"}\nINJECT'
    assert resolve_request_id("a" * 129) != "a" * 129
    assert resolve_request_id(None) and resolve_request_id("")
    # Errors are echoed too.
    assert (
        client.get("/v1/incidents/x", headers={"X-Request-ID": "err-1"}).headers["x-request-id"]
        == "err-1"
    )


# ------------------------------------------------------------------------------ logging


@pytest.fixture
def log_stream():
    stream = io.StringIO()
    yield stream
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_fabguard_handler", False):
            root.removeHandler(handler)
    root.setLevel(logging.WARNING)


def test_json_logs_carry_request_id_and_route(stack, log_stream):
    client, *_ = stack
    configure_logging("json", "INFO", stream=log_stream)
    client.get(
        "/v1/incidents/00000000-0000-4000-8000-000000000001",
        headers={**bearer("analyst"), "X-Request-ID": "req-json-1"},
    )
    lines = [json.loads(line) for line in log_stream.getvalue().splitlines()]
    access = [line for line in lines if line["logger"] == "fabguard.access"]
    assert len(access) == 1
    assert access[0]["request_id"] == "req-json-1"
    assert access[0]["method"] == "GET"
    assert access[0]["route"] == "/v1/incidents/{incident_id}"
    assert access[0]["status"] == 404 and access[0]["duration_ms"] >= 0
    assert access[0]["level"] == "INFO" and access[0]["timestamp"].endswith("+00:00")


def test_access_log_attributes_authenticated_requests_without_the_token(stack, log_stream):
    client, *_ = stack
    configure_logging("json", "INFO", stream=log_stream)
    client.get("/v1/incidents/x", headers=bearer("analyst"))
    client.get("/v1/incidents/x", headers={"Authorization": "Bearer not-a-valid-token-0000"})
    client.get("/v1/incidents/x")
    lines = [json.loads(line) for line in log_stream.getvalue().splitlines()]
    ok, bad_token, no_token = [line for line in lines if line["logger"] == "fabguard.access"]
    assert ok["role"] == "analyst" and ok["subject"] == "analyst"
    assert ok["client"] == "testclient"
    assert bad_token["status"] == 401 and "role" not in bad_token
    assert bad_token["client"] == "testclient" and no_token["status"] == 401
    assert TOKENS["analyst"] not in log_stream.getvalue()
    assert "not-a-valid-token-0000" not in log_stream.getvalue()


def test_interactive_docs_are_not_served_by_the_runtime_api(stack):
    client, *_ = stack
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404


def test_text_logs_are_single_line_with_request_id(stack, log_stream):
    client, *_ = stack
    configure_logging("text", "INFO", stream=log_stream)
    client.get("/v1/incidents/x", headers={**bearer("analyst"), "X-Request-ID": "req-text-1"})
    output = log_stream.getvalue().strip().splitlines()
    assert len(output) == 1 and "request_id=req-text-1" in output[0]


def test_probe_requests_are_not_logged_at_info(stack, log_stream):
    client, *_ = stack
    configure_logging("json", "INFO", stream=log_stream)
    for path in ("/livez", "/readyz", "/health", "/metrics"):
        client.get(path)
    assert log_stream.getvalue() == ""


def test_secrets_never_reach_logs(stack, log_stream):
    client, app, _, artifact_id = stack
    configure_logging(
        "json", "DEBUG", secrets=[TOKENS["producer"], "s3cr3t-api-key-value"], stream=log_stream
    )
    logger = logging.getLogger("fabguard.test")

    @app.get("/leak")
    def leak():
        logger.warning("calling provider with Authorization: Bearer %s", "sk-live-abcdef123456")
        logger.warning("raw producer token %s and key s3cr3t-api-key-value", TOKENS["producer"])
        logger.warning("db is postgresql+psycopg://fabguard:hunter2pass@db:5432/fabguard")
        try:
            raise RuntimeError(f"failed with token {TOKENS['producer']}")
        except RuntimeError:
            logger.exception("provider call failed")
        return {}

    client = TestClient(app)
    client.get("/leak")
    client.post("/v1/events", json={}, headers=bearer("producer"))  # 422 path
    client.get("/v1/incidents/x", headers={"Authorization": "Bearer wrong-token-0123456789"})
    client.get("/v1/incidents/x", headers=bearer("reviewer"))  # 403 path
    output = log_stream.getvalue()
    assert output
    for forbidden in (
        *TOKENS.values(),
        "sk-live-abcdef123456",
        "s3cr3t-api-key-value",
        "hunter2pass",
        "wrong-token-0123456789",
    ):
        assert forbidden not in output, forbidden
    assert "[REDACTED]" in output
    assert "postgresql+psycopg://fabguard:[REDACTED]@db:5432/fabguard" in output


def test_uvicorn_access_log_is_silenced_to_avoid_duplicates(log_stream):
    configure_logging("json", "INFO", stream=log_stream)
    access = logging.getLogger("uvicorn.access")
    assert access.propagate is False and access.handlers == []
    assert logging.getLogger("uvicorn.error").propagate is True


def test_settings_defaults_and_validation(monkeypatch):
    for name in ("LOG_FORMAT", "LOG_LEVEL", "WORKER_METRICS_PORT", "WORKER_SHUTDOWN_GRACE_SECONDS"):
        monkeypatch.delenv(f"FABGUARD_{name}", raising=False)
    defaults = RuntimeSettings(_env_file=None)
    assert defaults.log_format == "text" and defaults.log_level == "INFO"
    assert defaults.worker_metrics_port == 0 and defaults.worker_shutdown_grace_seconds == 20
    monkeypatch.setenv("FABGUARD_LOG_FORMAT", "JSON")
    monkeypatch.setenv("FABGUARD_LOG_LEVEL", "warning")
    monkeypatch.setenv("FABGUARD_WORKER_METRICS_PORT", "9100")
    configured = RuntimeSettings(_env_file=None)
    assert (configured.log_format, configured.log_level) == ("json", "WARNING")
    assert configured.worker_metrics_port == 9100
    monkeypatch.setenv("FABGUARD_WORKER_METRICS_PORT", "70000")
    with pytest.raises(ConfigurationError, match="FABGUARD_WORKER_METRICS_PORT"):
        RuntimeSettings(_env_file=None)


# ------------------------------------------------------------------------------ worker


def seed_delivery(tmp_path: Path):
    db = Database(f"sqlite:///{tmp_path / 'worker.db'}", artifact_root=tmp_path / "artifacts")
    db.artifact_root.mkdir()
    db.create_schema_for_tests()
    path = db.artifact_root / "evidence"
    path.write_bytes(b"x")
    artifact_id = db.register_artifact(
        artifact_key="worker:evidence", path=path, sha256=hashlib.sha256(b"x").hexdigest()
    )
    incident, _ = db.ingest_event(
        delivery_key="worker:event01",
        evidence_artifact_id=artifact_id,
        prediction={"score": 1},
        evidence_version="e1",
        model_version="m1",
        graph_version="g1",
        prompt_version="p1",
    )
    return db, incident["id"]


def completing_runner(db):
    def runner(incident, investigation, *, ensure_owned):
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="ready",
            content={},
            ticket_draft={"title": "Inspect"},
        )

    return runner


def delivery_row(db):
    from sqlalchemy import select

    from fabguard.storage import event_deliveries

    with db.engine.connect() as conn:
        return dict(conn.execute(select(event_deliveries)).first()._mapping)


def test_worker_counts_ready_and_insufficient_reports(tmp_path):
    db, incident_id = seed_delivery(tmp_path)
    metrics = WorkerMetrics(db)

    def insufficient(incident, investigation, *, ensure_owned):
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="insufficient_evidence",
            content={},
            ticket_draft=None,
        )

    worker = InvestigationWorker(db, insufficient, worker_id="w1", metrics=metrics)
    assert worker.run_once().outcome == "completed"
    db.request_investigation(incident_id, request_key="worker:revision2")
    worker.runner = completing_runner(db)
    assert worker.run_once().outcome == "completed"
    assert worker.run_once().outcome == "idle"
    from prometheus_client import generate_latest

    text = generate_latest(metrics.registry).decode()
    assert sample(text, "fabguard_investigations_total", outcome="insufficient_evidence") == 1
    assert sample(text, "fabguard_investigations_total", outcome="ready_for_review") == 1
    assert sample(text, "fabguard_investigation_duration_seconds_count") == 2
    assert sample(text, "fabguard_deliveries_pending") == 0


def test_worker_counts_failure_then_dead_letter(tmp_path):
    db, _ = seed_delivery(tmp_path)
    metrics = WorkerMetrics(db)

    def failing(incident, investigation, *, ensure_owned):
        raise RuntimeError("provider unavailable")

    worker = InvestigationWorker(db, failing, worker_id="w1", max_attempts=2, metrics=metrics)
    assert worker.run_once().outcome == "failed"
    assert worker.run_once().outcome == "failed"
    from prometheus_client import generate_latest

    text = generate_latest(metrics.registry).decode()
    assert sample(text, "fabguard_investigations_total", outcome="failed") == 1
    assert sample(text, "fabguard_investigations_total", outcome="dead") == 1
    assert sample(text, "fabguard_investigation_duration_seconds_count") == 2


def test_worker_counts_lost_lease(tmp_path):
    from fabguard.storage import LeaseLost

    db, _ = seed_delivery(tmp_path)
    metrics = WorkerMetrics(db)

    def losing(incident, investigation, *, ensure_owned):
        raise LeaseLost("stolen")

    worker = InvestigationWorker(db, losing, worker_id="w1", metrics=metrics)
    assert worker.run_once().outcome == "lease_lost"
    from prometheus_client import generate_latest

    assert (
        sample(
            generate_latest(metrics.registry).decode(),
            "fabguard_investigations_total",
            outcome="lease_lost",
        )
        == 1
    )


def test_investigation_outcome_labels_are_the_documented_set():
    assert set(INVESTIGATION_OUTCOMES) == {
        "ready_for_review",
        "insufficient_evidence",
        "failed",
        "dead",
        "lease_lost",
        "contended",
        "released",
        "infrastructure_error",
    }
    assert ApiMetrics().registry is not ApiMetrics().registry


# ------------------------------------------------------------------------------ shutdown


def test_shutdown_inside_grace_lets_the_investigation_finish(tmp_path):
    db, _ = seed_delivery(tmp_path)
    shutdown = ShutdownSignal(grace_seconds=60)

    def runner(incident, investigation, *, ensure_owned):
        shutdown.request()  # SIGTERM arrives mid-run
        ensure_owned()  # a graph-node boundary inside the grace window
        completing_runner(db)(incident, investigation, ensure_owned=ensure_owned)

    result = InvestigationWorker(db, runner, worker_id="w1", shutdown=shutdown).run_once()
    assert result.outcome == "completed"
    assert delivery_row(db)["status"] == "completed"


def test_shutdown_after_grace_releases_the_delivery_without_spending_an_attempt(tmp_path):
    db, incident_id = seed_delivery(tmp_path)
    shutdown = ShutdownSignal(grace_seconds=0)
    metrics = WorkerMetrics(db)

    def runner(incident, investigation, *, ensure_owned):
        shutdown.request()
        ensure_owned()  # next node boundary: grace is over, must stop here
        raise AssertionError("runner must not continue past an expired shutdown grace")

    worker = InvestigationWorker(db, runner, worker_id="w1", shutdown=shutdown, metrics=metrics)
    result = worker.run_once()
    assert result.outcome == "released" and result.incident_id == incident_id
    row = delivery_row(db)
    assert row["status"] == "pending" and row["attempts"] == 0
    assert row["lease_owner"] is None and "shutdown" in row["last_error"]
    # A new worker resumes the same revision and finishes it.
    other = InvestigationWorker(db, completing_runner(db), worker_id="w2")
    assert other.run_once().outcome == "completed"
    assert delivery_row(db)["status"] == "completed"
    from prometheus_client import generate_latest

    assert (
        sample(
            generate_latest(metrics.registry).decode(),
            "fabguard_investigations_total",
            outcome="released",
        )
        == 1
    )


def test_shutdown_after_report_saved_does_not_discard_finished_work(tmp_path):
    db, _ = seed_delivery(tmp_path)
    shutdown = ShutdownSignal(grace_seconds=0)

    def runner(incident, investigation, *, ensure_owned):
        completing_runner(db)(incident, investigation, ensure_owned=ensure_owned)
        shutdown.request()

    result = InvestigationWorker(db, runner, worker_id="w1", shutdown=shutdown).run_once()
    assert result.outcome == "completed"
    assert delivery_row(db)["status"] == "completed"


def test_loop_stops_claiming_once_shutdown_is_requested(tmp_path):
    db, _ = seed_delivery(tmp_path)
    shutdown = ShutdownSignal(grace_seconds=5)
    seen = []
    worker = InvestigationWorker(db, completing_runner(db), worker_id="w1", shutdown=shutdown)
    db.ingest_event(
        delivery_key="worker:event02",
        evidence_artifact_id=_artifact(db),
        prediction={"score": 1},
        evidence_version="e1",
        model_version="m1",
        graph_version="g1",
        prompt_version="p1",
    )

    def emit(result):
        seen.append(result.outcome)
        shutdown.request()  # stop after the first delivery

    assert run_loop(worker, shutdown, poll_seconds=0.01, once=False, emit=emit) == 0
    assert seen == ["completed"]
    assert delivery_row_count(db, "pending") == 1  # second delivery left for another worker


def _artifact(db):
    from sqlalchemy import select

    from fabguard.storage import artifact_references

    with db.engine.connect() as conn:
        return conn.execute(select(artifact_references.c.id)).scalar_one()


def delivery_row_count(db, status):
    from sqlalchemy import func, select

    from fabguard.storage import event_deliveries

    with db.engine.connect() as conn:
        return conn.execute(
            select(func.count())
            .select_from(event_deliveries)
            .where(event_deliveries.c.status == status)
        ).scalar_one()


def test_idle_sleep_is_interrupted_by_shutdown(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'idle.db'}", artifact_root=tmp_path)
    db.create_schema_for_tests()
    shutdown = ShutdownSignal(grace_seconds=5)
    worker = InvestigationWorker(db, lambda *a, **k: None, shutdown=shutdown)
    import threading

    threading.Timer(0.2, shutdown.request).start()
    started = time.monotonic()
    assert run_loop(worker, shutdown, poll_seconds=30, once=False, emit=lambda r: None) == 0
    assert time.monotonic() - started < 5


def test_signal_handlers_request_shutdown_and_are_restored():
    shutdown = ShutdownSignal(grace_seconds=5)
    previous = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
    restore = install_signal_handlers(shutdown)
    try:
        assert not shutdown.requested
        os.kill(os.getpid(), signal.SIGTERM)
        assert shutdown.requested
    finally:
        restore()
    assert {s: signal.getsignal(s) for s in previous} == previous


def test_real_sigterm_releases_inflight_delivery_and_exits_zero(tmp_path):
    """A real subprocess receives a real SIGTERM while the runner is mid-investigation."""

    helper = Path(__file__).parent / "support/sigterm_worker.py"
    started = tmp_path / "started"
    url = f"sqlite:///{tmp_path / 'proc.db'}"
    env = {**os.environ, "FABGUARD_LOG_FORMAT": "json"}
    process = subprocess.Popen(
        [sys.executable, str(helper), url, str(tmp_path / "artifacts"), str(started)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not started.exists() and time.monotonic() < deadline:
            assert process.poll() is None, process.communicate()
            time.sleep(0.05)
        assert started.exists(), "runner never started"
        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode == 0, stderr
    assert '"outcome": "released"' in stdout
    db = Database(url, artifact_root=tmp_path / "artifacts")
    row = delivery_row(db)
    assert row["status"] == "pending" and row["attempts"] == 0 and row["lease_owner"] is None


# ------------------------------------------------------------------------------ postgres


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_worker_entrypoint_serves_metrics_liveness_and_exits_zero_on_sigterm(
    postgres_runtime, tmp_path
):
    settings, _ = postgres_runtime
    port = free_port()
    env = {
        **os.environ,
        "FABGUARD_DATABASE_URL": settings.database_url,
        "FABGUARD_CHECKPOINT_DATABASE_URL": settings.checkpoint_database_url,
        "FABGUARD_ARTIFACT_ROOT": str(settings.artifact_root),
        "FABGUARD_LLM_PROVIDER": "offline",
        "FABGUARD_WORKER_METRICS_PORT": str(port),
        "FABGUARD_LOG_FORMAT": "json",
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "fabguard.worker", "--poll-seconds", "0.2"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        body = None
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and body is None:
            assert process.poll() is None, process.communicate()
            try:
                response = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=2)
                body = response.text if response.status_code == 200 else None
            except httpx.HTTPError:
                time.sleep(0.2)
        assert body is not None, "worker metrics endpoint never came up"
        assert "fabguard_investigations_total" in body
        assert sample(body, "fabguard_deliveries_pending") == 0
        # The idle loop keeps polling, so liveness is up and the poll timestamp advances.
        assert httpx.get(f"http://127.0.0.1:{port}/livez", timeout=2).json() == {"status": "alive"}
        first = sample(body, "fabguard_worker_last_poll_timestamp_seconds")
        time.sleep(0.6)
        later = httpx.get(f"http://127.0.0.1:{port}/metrics", timeout=2).text
        assert sample(later, "fabguard_worker_last_poll_timestamp_seconds") > first
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode == 0


def test_json_logs_drop_uvicorns_ansi_color_message():
    stream = io.StringIO()
    configure_logging("json", "INFO", stream=stream)
    logging.getLogger("uvicorn.error").error(
        "Started server", extra={"color_message": "\x1b[32mStarted\x1b[0m server"}
    )
    line = json.loads(stream.getvalue().strip().splitlines()[-1])
    assert line["message"] == "Started server"
    assert "color_message" not in line and "\x1b" not in json.dumps(line)


# ------------------------------------------------------------------------------ worker liveness


def test_heartbeat_goes_stale_and_recovers():
    now = [100.0]
    heartbeat = Heartbeat(30, clock=lambda: now[0])
    assert heartbeat.alive
    now[0] += 31
    assert not heartbeat.alive and heartbeat.age_seconds == 31
    heartbeat.beat()
    assert heartbeat.alive


def test_worker_http_serves_truthful_livez_and_metrics():
    metrics = WorkerMetrics()
    now = [0.0]
    heartbeat = Heartbeat(30, gauge=metrics.last_poll, clock=lambda: now[0])
    server, _ = start_worker_http_server(0, metrics.registry, heartbeat)
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        live = httpx.get(f"{base}/livez")
        assert live.status_code == 200 and live.json() == {"status": "alive"}
        now[0] += 45  # the poll loop has not completed an iteration for 45 s
        stalled = httpx.get(f"{base}/livez")
        assert stalled.status_code == 503
        assert stalled.json()["status"] == "stalled"
        assert stalled.json()["seconds_since_last_poll"] == 45.0
        # Metrics stay available while the loop is stalled, so the stall can be alerted on.
        text = httpx.get(f"{base}/metrics").text
        assert "fabguard_worker_last_poll_timestamp_seconds" in text
        heartbeat.beat()
        assert httpx.get(f"{base}/livez").status_code == 200
    finally:
        server.shutdown()
        server.server_close()

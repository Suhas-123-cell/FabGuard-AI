from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from fabguard.api import Principal, create_app
from fabguard.storage import Database


@pytest.fixture
def api(tmp_path: Path):
    db = Database(f"sqlite:///{tmp_path / 'api.db'}", artifact_root=tmp_path / "artifacts")
    db.artifact_root.mkdir()
    db.create_schema_for_tests()
    evidence = db.artifact_root / "evidence.bin"
    evidence.write_bytes(b"evidence")
    artifact_id = db.register_artifact(
        artifact_key="evidence:0001", path=evidence, sha256=hashlib.sha256(b"evidence").hexdigest()
    )
    app = create_app(
        db,
        api_keys={
            "producer-token": Principal("replay", frozenset({"producer"})),
            "analyst-token": Principal("analyst", frozenset({"analyst"})),
            "reviewer-token": Principal("reviewer-1", frozenset({"reviewer"})),
        },
    )
    return TestClient(app), db, artifact_id


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def create_incident(client: TestClient, artifact_id: str) -> str:
    body = {
        "evidence_artifact_id": artifact_id,
        "prediction": {
            "score": 0.9,
            "threshold": 0.5,
            "decision": "abnormal",
            "evaluation_scope": "held-out bearing",
        },
        "evidence_version": "ev1",
        "model_version": "m1",
        "graph_version": "g1",
        "prompt_version": "p1",
    }
    response = client.post(
        "/v1/events",
        json=body,
        headers={**auth("producer-token"), "Idempotency-Key": "event:api-0001"},
    )
    assert response.status_code == 201, response.text
    return response.json()["incident"]["id"]


def test_auth_and_event_idempotency(api):
    client, _, artifact_id = api
    assert client.post("/v1/events", json={}).status_code == 401
    assert client.get("/health").json() == {"status": "ready"}
    incident_id = create_incident(client, artifact_id)
    body = {
        "evidence_artifact_id": artifact_id,
        "prediction": {
            "score": 0.9,
            "threshold": 0.5,
            "decision": "abnormal",
            "evaluation_scope": "held-out bearing",
        },
        "evidence_version": "ev1",
        "model_version": "m1",
        "graph_version": "g1",
        "prompt_version": "p1",
    }
    duplicate = client.post(
        "/v1/events",
        json=body,
        headers={**auth("producer-token"), "Idempotency-Key": "event:api-0001"},
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["created"] is False
    assert duplicate.json()["incident"]["id"] == incident_id
    # A client retrying after a timeout parses both responses the same way.
    first = client.get(f"/v1/incidents/{incident_id}", headers=auth("analyst-token")).json()
    assert set(duplicate.json()["incident"]) == set(first)
    assert (
        client.get(f"/v1/incidents/{incident_id}", headers=auth("producer-token")).status_code
        == 403
    )
    assert (
        client.get(f"/v1/incidents/{incident_id}", headers=auth("analyst-token")).status_code == 200
    )


def test_event_rejects_prediction_with_inconsistent_decision(api):
    client, _, artifact_id = api
    response = client.post(
        "/v1/events",
        json={
            "evidence_artifact_id": artifact_id,
            "prediction": {
                "score": 0.9,
                "threshold": 0.5,
                "decision": "healthy",
                "evaluation_scope": "held-out bearing",
            },
            "evidence_version": "ev1",
            "model_version": "m1",
            "graph_version": "g1",
            "prompt_version": "p1",
        },
        headers={**auth("producer-token"), "Idempotency-Key": "event:inconsistent"},
    )

    assert response.status_code == 422


def test_unknown_artifact_and_reviewer_impersonation_are_rejected(api):
    client, db, artifact_id = api
    body = {
        "evidence_artifact_id": "art_" + "0" * 32,
        "prediction": {
            "score": 1,
            "threshold": 0.5,
            "decision": "abnormal",
            "evaluation_scope": "test",
        },
        "evidence_version": "ev1",
        "model_version": "m1",
        "graph_version": "g1",
        "prompt_version": "p1",
    }
    response = client.post(
        "/v1/events",
        json=body,
        headers={**auth("producer-token"), "Idempotency-Key": "event:unknown1"},
    )
    assert response.status_code == 404
    incident_id = create_incident(client, artifact_id)
    db.save_report(
        incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    response = client.post(
        f"/v1/incidents/{incident_id}/approve",
        json={
            "report_revision": 1,
            "action": "create_internal_ticket",
            "reviewer_id": "someone-else",
        },
        headers={**auth("reviewer-token"), "Idempotency-Key": "approval:api1"},
    )
    assert response.status_code == 403


def test_approval_is_bound_to_authenticated_reviewer(api):
    client, db, artifact_id = api
    incident_id = create_incident(client, artifact_id)
    db.save_report(
        incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    headers = {**auth("reviewer-token"), "Idempotency-Key": "approval:api2"}
    first = client.post(
        f"/v1/incidents/{incident_id}/approve",
        json={"report_revision": 1, "action": "create_internal_ticket"},
        headers=headers,
    )
    second = client.post(
        f"/v1/incidents/{incident_id}/approve",
        json={"report_revision": 1, "action": "create_internal_ticket"},
        headers=headers,
    )
    assert first.status_code == 200 and first.json()["created"] is True
    assert second.status_code == 200 and second.json()["created"] is False
    refreshed = client.get(f"/v1/incidents/{incident_id}", headers=auth("reviewer-token"))
    assert len(refreshed.json()["tickets"]) == 1


def test_readiness_fails_when_migrations_are_missing(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'empty.db'}", artifact_root=tmp_path)
    client = TestClient(create_app(db, api_keys={}))
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json() == {"detail": "runtime database unavailable"}


def test_database_outage_on_a_request_is_a_503_and_the_cause_is_logged(tmp_path, caplog):
    """An unmigrated SQLite database raises the same error class as a lost connection."""
    db = Database(f"sqlite:///{tmp_path / 'empty.db'}", artifact_root=tmp_path)
    app = create_app(db, api_keys={"analyst-token": Principal("a", frozenset({"analyst"}))})
    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="fabguard.api"):
        response = client.get("/v1/incidents", headers=auth("analyst-token"))
    assert response.status_code == 503
    assert response.json() == {"detail": "runtime database unavailable"}
    record = next(r for r in caplog.records if "database error" in r.getMessage())
    assert record.error == "OperationalError" and "no such table" in record.error_message
    assert record.route == "/v1/incidents" and record.outage is True


def test_database_fault_that_is_not_an_outage_is_a_500_with_its_cause_logged(
    api, monkeypatch, caplog
):
    """A revoked grant must not look like an outage, and must not leak the statement."""
    client, db, _ = api
    driver_error = psycopg.errors.InsufficientPrivilege(
        "permission denied for table incidents\nDETAIL:  Key (id)=(secret-value) is private."
    )

    def denied(*args, **kwargs):
        raise ProgrammingError("SELECT * FROM incidents WHERE id = %(id)s", {"id": 1}, driver_error)

    monkeypatch.setattr(db, "list_incidents", denied)
    with caplog.at_level(logging.ERROR, logger="fabguard.api"):
        response = TestClient(client.app, raise_server_exceptions=False).get(
            "/v1/incidents", headers=auth("analyst-token")
        )
    assert response.status_code == 500
    assert response.json() == {"detail": "runtime database error"}
    record = next(r for r in caplog.records if "database error" in r.getMessage())
    assert record.error == "InsufficientPrivilege" and record.outage is False
    assert record.error_message == "permission denied for table incidents"
    assert "secret-value" not in caplog.text and "SELECT" not in caplog.text


def test_an_exhausted_connection_pool_is_a_503_not_a_defect(api, monkeypatch, caplog):
    """Every connection busy for ``pool_timeout`` is overload: the client should retry."""
    client, db, _ = api

    def exhausted(*args, **kwargs):
        raise PoolTimeout("QueuePool limit of size 5 overflow 10 reached, connection timed out")

    monkeypatch.setattr(db, "list_incidents", exhausted)
    with caplog.at_level(logging.ERROR, logger="fabguard.api"):
        response = TestClient(client.app, raise_server_exceptions=False).get(
            "/v1/incidents", headers=auth("analyst-token")
        )
    assert response.status_code == 503
    assert response.json() == {"detail": "runtime database unavailable"}
    record = next(r for r in caplog.records if "database error" in r.getMessage())
    assert record.error == "TimeoutError" and record.outage is True


@pytest.mark.parametrize(
    ("token", "path"),
    [
        ("producer-token", "/v1/events"),
        ("analyst-token", "/v1/incidents/{incident_id}/investigations"),
        ("reviewer-token", "/v1/incidents/{incident_id}/approve"),
    ],
)
def test_every_write_requires_an_idempotency_key(api, token, path):
    client, _, artifact_id = api
    incident_id = create_incident(client, artifact_id)
    body = {
        "/v1/events": {
            "evidence_artifact_id": artifact_id,
            "prediction": {
                "score": 0.9,
                "threshold": 0.5,
                "decision": "abnormal",
                "evaluation_scope": "held-out bearing",
            },
            "evidence_version": "ev1",
            "model_version": "m1",
            "graph_version": "g1",
            "prompt_version": "p1",
        },
    }.get(path, {"report_revision": 1, "action": "create_internal_ticket"})
    response = client.post(path.format(incident_id=incident_id), json=body, headers=auth(token))
    assert response.status_code == 400
    assert response.json() == {"detail": "Idempotency-Key header is required"}


def test_second_investigation_while_one_is_pending_is_a_409(api):
    """Distinct Idempotency-Keys must not queue unbounded revisions."""
    client, _, artifact_id = api
    incident_id = create_incident(client, artifact_id)
    url = f"/v1/incidents/{incident_id}/investigations"
    # The ingest already queued revision 1, so any new key conflicts until it finishes.
    for key in ("analyst:retry-0001", "analyst:retry-0002"):
        response = client.post(url, headers={**auth("analyst-token"), "Idempotency-Key": key})
        assert response.status_code == 409
        assert "in progress" in response.json()["detail"]
    detail = client.get(f"/v1/incidents/{incident_id}", headers=auth("analyst-token")).json()
    assert [item["revision"] for item in detail["investigations"]] == [1]


def test_missing_artifact_file_is_a_503_not_a_generic_500(api):
    client, db, artifact_id = api
    for path in (db.artifact_root / "objects").iterdir():
        path.unlink()
    body = {
        "evidence_artifact_id": artifact_id,
        "prediction": {
            "score": 0.9,
            "threshold": 0.5,
            "decision": "abnormal",
            "evaluation_scope": "s",
        },
        "evidence_version": "ev1",
        "model_version": "m1",
        "graph_version": "g1",
        "prompt_version": "p1",
    }
    response = client.post(
        "/v1/events",
        json=body,
        headers={**auth("producer-token"), "Idempotency-Key": "event:api-9999"},
    )
    assert response.status_code == 503
    assert response.json() == {"detail": "artifact storage unavailable"}


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
def test_authorization_scheme_is_case_insensitive(api, scheme):
    """RFC 7235: the auth scheme is matched without regard to case."""
    client, _, _ = api
    response = client.get(
        "/v1/incidents/00000000-0000-0000-0000-000000000000",
        headers={"Authorization": f"{scheme} reviewer-token"},
    )
    assert response.status_code == 404  # authenticated; the incident does not exist
    wrong = client.get(
        "/v1/incidents/00000000-0000-0000-0000-000000000000",
        headers={"Authorization": f"{scheme} wrong-token"},
    )
    assert wrong.status_code == 401


def test_approval_key_leaves_room_for_the_ticket_prefix(api):
    """The ticket key is 'ticket:<key>' in a varchar(200) column, so the longest key is 193."""
    client, db, artifact_id = api
    incident_id = create_incident(client, artifact_id)
    db.save_report(
        incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    body = {"report_revision": 1, "action": "create_internal_ticket"}
    too_long = client.post(
        f"/v1/incidents/{incident_id}/approve",
        json=body,
        headers={**auth("reviewer-token"), "Idempotency-Key": "k" * 194},
    )
    assert too_long.status_code == 422
    longest = client.post(
        f"/v1/incidents/{incident_id}/approve",
        json=body,
        headers={**auth("reviewer-token"), "Idempotency-Key": "k" * 193},
    )
    assert longest.status_code == 200 and longest.json()["created"] is True


def _event_body(artifact_id: str, **prediction) -> str:
    """A JSON text: ``json=`` refuses the non-finite constants NaN and Infinity."""
    fields = {
        "score": "0.9",
        "threshold": "0.5",
        "decision": '"abnormal"',
        "evaluation_scope": '"held-out bearing"',
    }
    fields.update({key: str(value) for key, value in prediction.items()})
    prediction_json = ",".join(f'"{key}":{value}' for key, value in fields.items())
    return (
        f'{{"evidence_artifact_id":"{artifact_id}","prediction":{{{prediction_json}}},'
        '"evidence_version":"ev1","model_version":"m1","graph_version":"g1","prompt_version":"p1"}'
    )


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize("field", ["score", "threshold"])
def test_non_finite_prediction_is_a_422_that_does_not_echo_the_input(api, constant, field):
    client, _, artifact_id = api
    response = client.post(
        "/v1/events",
        content=_event_body(artifact_id, **{field: constant}),
        headers={
            **auth("producer-token"),
            "Content-Type": "application/json",
            "Idempotency-Key": "event:non-finite",
        },
    )
    assert response.status_code == 422, response.text
    errors = response.json()["detail"]
    assert errors and errors[0]["loc"][:3] == ["body", "prediction", field]
    assert constant.lstrip("-").lower() not in response.text.lower()


def test_malformed_json_is_a_422_after_authentication(api):
    client, _, _ = api
    headers = {"Content-Type": "application/json", "Idempotency-Key": "event:malformed"}
    assert client.post("/v1/events", content="{not json", headers=headers).status_code == 401
    assert (
        client.post(
            "/v1/events", content="{not json", headers={**headers, **auth("analyst-token")}
        ).status_code
        == 403
    )
    response = client.post(
        "/v1/events", content="{not json", headers={**headers, **auth("producer-token")}
    )
    assert response.status_code == 422


def test_invalid_body_still_reports_each_validation_error(api):
    client, _, _ = api
    response = client.post(
        "/v1/events",
        json={"evidence_artifact_id": "short", "extra": 1},
        headers={**auth("producer-token"), "Idempotency-Key": "event:invalid-body"},
    )
    assert response.status_code == 422
    locations = {tuple(error["loc"]) for error in response.json()["detail"]}
    assert ("body", "evidence_artifact_id") in locations
    assert ("body", "extra") in locations
    assert ("body", "prediction") in locations


def test_oversized_body_is_refused_before_it_is_parsed(api):
    client, _, artifact_id = api
    headers = {
        **auth("producer-token"),
        "Content-Type": "application/json",
        "Idempotency-Key": "event:oversized",
    }
    padding = " " * (2 * 1024 * 1024)
    declared = client.post(
        "/v1/events", content=_event_body(artifact_id) + padding, headers=headers
    )
    assert declared.status_code == 413
    assert declared.json() == {"detail": "request body too large"}

    def chunks():  # no Content-Length: the limit must hold for a streamed body too
        yield _event_body(artifact_id).encode()
        for _ in range(64):
            yield b" " * 32768

    streamed = client.post("/v1/events", content=chunks(), headers=headers)
    assert streamed.status_code == 413
    assert (
        client.post("/v1/events", content=_event_body(artifact_id), headers=headers).status_code
        == 201
    )


def test_malformed_incident_id_is_a_404_on_every_route(api):
    client, _, _ = api
    reviewer = {**auth("reviewer-token"), "Idempotency-Key": "approval:badid01"}
    analyst = {**auth("analyst-token"), "Idempotency-Key": "analyst:badid01"}
    assert client.get("/v1/incidents/nope", headers=auth("analyst-token")).status_code == 404
    assert client.post("/v1/incidents/nope/investigations", headers=analyst).status_code == 404
    response = client.post(
        "/v1/incidents/nope/approve",
        json={"report_revision": 1, "action": "create_internal_ticket"},
        headers=reviewer,
    )
    assert response.status_code == 404


def test_approving_a_revision_that_does_not_exist_is_a_404_not_a_stale_conflict(api):
    client, db, artifact_id = api
    incident_id = create_incident(client, artifact_id)
    db.save_report(
        incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    response = client.post(
        f"/v1/incidents/{incident_id}/approve",
        json={"report_revision": 9, "action": "create_internal_ticket"},
        headers={**auth("reviewer-token"), "Idempotency-Key": "approval:futurerev"},
    )
    assert response.status_code == 404
    assert "stale" not in response.text


def _event(client: TestClient, artifact_id: str, key: str):
    body = {
        "evidence_artifact_id": artifact_id,
        "prediction": {
            "score": 0.9,
            "threshold": 0.5,
            "decision": "abnormal",
            "evaluation_scope": "held-out bearing",
        },
        "evidence_version": "ev1",
        "model_version": "m1",
        "graph_version": "g1",
        "prompt_version": "p1",
    }
    return client.post(
        "/v1/events", json=body, headers={**auth("producer-token"), "Idempotency-Key": key}
    )


def test_an_analyst_cannot_pre_claim_the_key_the_server_derives_for_a_producer(api):
    """The server stores event:<sha256(delivery key)> as the first revision's request key."""
    client, _, artifact_id = api
    incident_id = create_incident(client, artifact_id)
    victim_key = "evt-key-9999"
    derived = "event:" + hashlib.sha256(victim_key.encode()).hexdigest()
    claim = client.post(
        f"/v1/incidents/{incident_id}/investigations",
        headers={**auth("analyst-token"), "Idempotency-Key": derived},
    )
    assert claim.status_code == 422 and "reserved" in claim.json()["detail"]
    # The producer's first call, and its retry, still work.
    assert _event(client, artifact_id, victim_key).status_code == 201
    assert _event(client, artifact_id, victim_key).status_code == 200


def test_a_producer_cannot_pre_claim_the_key_the_server_derives_for_an_analyst(api):
    client, db, artifact_id = api
    incident_id = create_incident(client, artifact_id)
    db.save_report(
        incident_id, revision=1, status="insufficient_evidence", content={}, ticket_draft=None
    )
    victim_key = "analyst:retry-0001"
    derived = "investigation:" + hashlib.sha256(victim_key.encode()).hexdigest()
    claim = _event(client, artifact_id, derived)
    assert claim.status_code == 422 and "reserved" in claim.json()["detail"]
    response = client.post(
        f"/v1/incidents/{incident_id}/investigations",
        headers={**auth("analyst-token"), "Idempotency-Key": victim_key},
    )
    assert response.status_code == 202 and response.json()["created"] is True


def test_reusing_an_approval_key_for_another_incident_is_a_409(api):
    client, db, artifact_id = api
    first = create_incident(client, artifact_id)
    second = _event(client, artifact_id, "event:api-0002").json()["incident"]["id"]
    for incident_id in (first, second):
        db.save_report(
            incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
        )
    body = {"report_revision": 1, "action": "create_internal_ticket"}
    headers = {**auth("reviewer-token"), "Idempotency-Key": "approval:shared-key"}
    assert (
        client.post(f"/v1/incidents/{first}/approve", json=body, headers=headers).status_code == 200
    )
    response = client.post(f"/v1/incidents/{second}/approve", json=body, headers=headers)
    assert response.status_code == 409
    assert "another approval" in response.json()["detail"]


def test_incidents_can_be_listed_by_state_for_analysts_and_reviewers(api):
    client, db, artifact_id = api
    waiting = create_incident(client, artifact_id)
    reviewed = _event(client, artifact_id, "event:api-0002").json()["incident"]["id"]
    for incident_id in (waiting, reviewed):
        db.save_report(
            incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
        )
    pending = _event(client, artifact_id, "event:api-0003").json()["incident"]["id"]
    approved = client.post(
        f"/v1/incidents/{reviewed}/approve",
        json={"report_revision": 1, "action": "create_internal_ticket"},
        headers={**auth("reviewer-token"), "Idempotency-Key": "approval:list-0001"},
    )
    assert approved.status_code == 200

    assert client.get("/v1/incidents").status_code == 401
    assert client.get("/v1/incidents", headers=auth("producer-token")).status_code == 403
    for token in ("analyst-token", "reviewer-token"):
        response = client.get("/v1/incidents?state=review", headers=auth(token))
        assert response.status_code == 200
        rows = {row["id"]: row for row in response.json()["incidents"]}
        assert set(rows) == {waiting, reviewed}
        # State stays review after an approval, so the ticket count tells the two apart.
        assert rows[waiting]["ticket_count"] == 0 and rows[reviewed]["ticket_count"] == 1
        assert {"state", "prediction", "created_at", "model_version"} <= set(rows[waiting])
    everything = client.get("/v1/incidents", headers=auth("analyst-token")).json()["incidents"]
    assert {row["id"] for row in everything} == {waiting, reviewed, pending}
    assert everything[0]["id"] == pending  # newest first


def test_incident_list_is_paged_and_validates_its_parameters(api):
    client, _, artifact_id = api
    for index in range(3):
        assert _event(client, artifact_id, f"event:page-{index:04d}").status_code == 201
    headers = auth("analyst-token")
    first = client.get("/v1/incidents?limit=2", headers=headers).json()["incidents"]
    rest = client.get("/v1/incidents?limit=2&offset=2", headers=headers).json()["incidents"]
    assert len(first) == 2 and len(rest) == 1
    assert not {row["id"] for row in first} & {row["id"] for row in rest}
    for query in ("limit=0", "limit=101", "offset=-1", "state=done"):
        assert client.get(f"/v1/incidents?{query}", headers=headers).status_code == 422
    # PostgreSQL's bigint ends at 2**63 - 1; an offset past the cap must not reach the database.
    for offset in (1_000_001, 2**63, 2**70):
        response = client.get(f"/v1/incidents?offset={offset}", headers=headers)
        assert response.status_code == 422, offset
    assert client.get("/v1/incidents?offset=1000000", headers=headers).status_code == 200


@pytest.mark.parametrize(
    "field", ["evidence_version", "model_version", "graph_version", "prompt_version"]
)
def test_a_nul_character_in_a_version_is_a_422_before_the_database(api, field):
    """PostgreSQL refuses NUL in text, which would surface as a 500 that looks like a fault."""
    client, db, artifact_id = api
    body = {
        "evidence_artifact_id": artifact_id,
        "prediction": {
            "score": 0.9,
            "threshold": 0.5,
            "decision": "abnormal",
            "evaluation_scope": "held-out bearing",
        },
        "evidence_version": "ev1",
        "model_version": "m1",
        "graph_version": "g1",
        "prompt_version": "p1",
    }
    body[field] = "a\x00b"
    response = client.post(
        "/v1/events",
        json=body,
        headers={**auth("producer-token"), "Idempotency-Key": "event:nul-0001"},
    )
    assert response.status_code == 422
    assert "\x00" not in response.text and "\\u0000" not in response.text
    assert db.list_incidents() == []


def test_a_nul_character_in_the_evaluation_scope_or_reviewer_is_a_422(api):
    client, db, artifact_id = api
    response = client.post(
        "/v1/events",
        content=_event_body(artifact_id, evaluation_scope='"a\\u0000b"'),
        headers={
            **auth("producer-token"),
            "Idempotency-Key": "event:nul-0002",
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 422
    assert db.list_incidents() == []
    incident_id = create_incident(client, artifact_id)
    response = client.post(
        f"/v1/incidents/{incident_id}/approve",
        json={
            "report_revision": 1,
            "action": "create_internal_ticket",
            "reviewer_id": "local\x00reviewer",
        },
        headers={**auth("reviewer-token"), "Idempotency-Key": "approval:nul-0001"},
    )
    assert response.status_code == 422


def test_a_failed_incident_tells_the_analyst_why(api):
    client, db, artifact_id = api
    incident_id = create_incident(client, artifact_id)
    event = db.claim_event("worker-a", max_attempts=1)
    db.mark_investigation_running(db.get_investigation_revision(incident_id, 1)["id"])
    assert (
        db.fail_event(event.id, "worker-a", "selected window index is outside", max_attempts=1)
        == "dead"
    )

    body = client.get(f"/v1/incidents/{incident_id}", headers=auth("analyst-token")).json()
    assert body["state"] == "failed"
    assert body["investigations"][0]["failure_reason"] == "selected window index is outside"

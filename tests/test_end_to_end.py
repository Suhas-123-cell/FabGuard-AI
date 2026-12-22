from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from fabguard.api import Principal, create_app
from fabguard.graph import (
    InvestigationGraph,
    build_langgraph,
    pooled_postgres_saver,
    postgres_saver_factory,
)
from fabguard.llm import LocalTemplateLLM, TransientLLMError
from fabguard.replay import register_and_submit
from fabguard.retrieval import postgres_retriever
from fabguard.worker import InvestigationWorker, RuntimeGraphRunner, ShutdownSignal


def submit(replay, settings, url):
    return register_and_submit(
        replay,
        database_url=settings.database_url,
        api_url=url,
        api_token=settings.producer_token,
        artifact_root=settings.artifact_root,
    )


@pytest.mark.parametrize("adaptive", [False, True])
def test_real_http_replay_to_review_and_idempotent_ticket(live_api, replay_fixture, adaptive):
    url, settings, db = live_api
    first = submit(replay_fixture, settings, url)
    duplicate = submit(replay_fixture, settings, url)
    incident_id = first["incident"]["id"]
    assert first["created"] and not duplicate["created"]
    assert duplicate["incident"]["id"] == incident_id
    llm = LocalTemplateLLM()
    with postgres_saver_factory(settings.checkpoint_url) as saver:
        graph = build_langgraph(
            InvestigationGraph(postgres_retriever(settings.database_url), llm, adaptive=adaptive),
            checkpointer=saver,
        )
        worker = InvestigationWorker(db, RuntimeGraphRunner(db, graph))
        assert worker.run_once().outcome == "completed"
        assert worker.run_once().outcome == "idle"
        reviewer = {"Authorization": f"Bearer {settings.reviewer_token}"}
        producer = {"Authorization": f"Bearer {settings.producer_token}"}
        endpoint = f"{url}/v1/incidents/{incident_id}"
        assert httpx.get(endpoint, headers=producer).status_code == 403
        report = httpx.get(endpoint, headers=reviewer).json()["reports"][0]
        assert report["status"] == "ready"
        assert report["content"]["verification"]["passed"]
        assert report["content"]["initial_passages"]
        body = {"report_revision": 1, "action": "create_internal_ticket"}
        assert httpx.post(endpoint + "/approve", headers=producer, json=body).status_code == 403
        headers = {**reviewer, "Idempotency-Key": "approval:e2e-fixture"}
        approval = httpx.post(endpoint + "/approve", headers=headers, json=body)
        repeated = httpx.post(endpoint + "/approve", headers=headers, json=body)
        assert approval.status_code == repeated.status_code == 200
        assert approval.json()["created"] and not repeated.json()["created"]
        assert approval.json()["ticket"]["id"] == repeated.json()["ticket"]["id"]
        analyst = {"Authorization": f"Bearer {settings.analyst_token}"}
        revision = httpx.post(
            endpoint + "/investigations",
            headers={
                **analyst,
                "Idempotency-Key": "revision:e2e-fixture",
            },
        )
        assert revision.status_code == 202
        # Revision 1 already has its ticket, so approving it again never creates another one,
        # with the first key or a new one, before or after revision 2 is requested.
        for key in ("approval:e2e-fixture", "approval:e2e-second-reviewer"):
            again = httpx.post(
                endpoint + "/approve", headers={**reviewer, "Idempotency-Key": key}, json=body
            )
            assert again.status_code == 200 and not again.json()["created"]
            assert again.json()["ticket"]["id"] == approval.json()["ticket"]["id"]
        assert worker.run_once().outcome == "completed"
        refreshed = httpx.get(endpoint, headers=reviewer).json()
        assert [item["revision"] for item in refreshed["reports"]] == [1, 2]
        assert len(refreshed["tickets"]) == 1
        assert llm.usage.logical_calls == 2


@pytest.mark.parametrize("crash_point", ["initial_retrieval", "planner", "inflight"])
def test_process_crash_resumes_postgres_worker(live_api, replay_fixture, crash_point, tmp_path):
    url, settings, db = live_api
    incident_id = submit(replay_fixture, settings, url)["incident"]["id"]
    log = tmp_path / "calls.jsonl"
    environment = {
        **os.environ,
        "FABGUARD_DATABASE_URL": settings.database_url,
        "FABGUARD_CHECKPOINT_DATABASE_URL": settings.checkpoint_url,
        "FABGUARD_ARTIFACT_ROOT": str(settings.artifact_root),
        "FABGUARD_CRASH_POINT": crash_point,
        "FABGUARD_TEST_CALL_LOG": str(log),
    }
    helper = Path(__file__).parent / "support/crash_worker.py"
    crashed = subprocess.run(
        [sys.executable, str(helper)], env=environment, timeout=30, capture_output=True, text=True
    )
    assert crashed.returncode == 17, crashed.stderr
    assert not db.get_incident(incident_id)["reports"]
    with db.engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE event_deliveries SET lease_expires_at = now() - interval '1 second' "
                "WHERE incident_id = :incident"
            ),
            {"incident": incident_id},
        )
    environment["FABGUARD_CRASH_POINT"] = ""
    resumed = subprocess.run(
        [sys.executable, str(helper)], env=environment, timeout=30, capture_output=True, text=True
    )
    assert resumed.returncode == 0, resumed.stderr
    assert json.loads(resumed.stdout)["outcome"] == "completed"
    calls = [json.loads(line)["call"] for line in log.read_text().splitlines()]
    assert calls.count("retrieval") == 1
    # A provider-accepted call that never reached a checkpoint can repeat.
    assert calls.count("llm") == (2 if crash_point == "inflight" else 1)
    report = db.get_incident(incident_id)["reports"][0]
    assert report["status"] == "ready"
    assert report["content"]["retrieval_count"] == report["content"]["llm_call_count"] == 1


class OnceFlakyLLM:
    """Delegates to the offline template LLM; the first call hits a provider outage."""

    def __init__(self):
        self.inner = LocalTemplateLLM()
        self.usage = self.inner.usage
        self.calls = 0

    def complete(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            raise TransientLLMError("provider unavailable")
        return self.inner.complete(**kwargs)


def test_provider_outage_resumes_from_the_postgres_checkpoint(live_api, replay_fixture):
    """Against real PostgreSQL, the retry resumes at the planner, retrieval is not redone."""
    url, settings, db = live_api
    incident_id = submit(replay_fixture, settings, url)["incident"]["id"]
    llm = OnceFlakyLLM()
    with pooled_postgres_saver(settings.checkpoint_url) as saver:
        graph = build_langgraph(
            InvestigationGraph(postgres_retriever(settings.database_url), llm, adaptive=False),
            checkpointer=saver,
        )
        worker = InvestigationWorker(db, RuntimeGraphRunner(db, graph), max_attempts=3)
        assert worker.run_once().outcome == "infrastructure_error"
        assert db.get_incident(incident_id)["reports"] == []
        assert worker.run_once().outcome == "completed"
    report = db.get_incident(incident_id)["reports"][0]
    assert report["status"] == "ready"
    assert report["content"]["retrieval_count"] == 1


def test_sigterm_grace_expiry_releases_at_a_node_boundary_and_another_worker_resumes(
    live_api, replay_fixture
):
    """The unverified part of the shutdown contract: a real graph, a real checkpointer."""
    url, settings, db = live_api
    incident_id = submit(replay_fixture, settings, url)["incident"]["id"]
    shutdown = ShutdownSignal(grace_seconds=0)

    class ShutdownDuringPlanner(LocalTemplateLLM):
        done = False

        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            if not self.done:
                self.done = True
                shutdown.request()
            return result

    llm = ShutdownDuringPlanner()
    with pooled_postgres_saver(settings.checkpoint_url) as saver:
        graph = build_langgraph(
            InvestigationGraph(postgres_retriever(settings.database_url), llm, adaptive=False),
            checkpointer=saver,
        )
        first = InvestigationWorker(
            db, RuntimeGraphRunner(db, graph), worker_id="draining", shutdown=shutdown
        )
        assert first.run_once().outcome == "released"
        assert db.get_incident(incident_id)["reports"] == []
        with db.engine.connect() as connection:
            row = connection.execute(
                text("SELECT status, attempts FROM event_deliveries WHERE incident_id = :i"),
                {"i": incident_id},
            ).one()
        assert tuple(row) == ("pending", 0)
        second = InvestigationWorker(db, RuntimeGraphRunner(db, graph), worker_id="replacement")
        assert second.run_once().outcome == "completed"
    assert db.get_incident(incident_id)["reports"][0]["status"] == "ready"


def test_delivery_that_kills_every_worker_is_dead_lettered_on_postgres(live_api, replay_fixture):
    """On real PostgreSQL (SKIP LOCKED path), a worker-killing delivery is dead-lettered."""
    url, settings, db = live_api
    incident_id = submit(replay_fixture, settings, url)["incident"]["id"]
    for expected in (1, 2, 3):
        event = db.claim_event("doomed", lease_seconds=60, max_attempts=3)
        assert event is not None and event.attempts == expected
        with db.engine.begin() as connection:
            connection.execute(
                text(
                    "UPDATE event_deliveries SET lease_expires_at = now() - interval '1 second' "
                    "WHERE incident_id = :i"
                ),
                {"i": incident_id},
            )
    assert db.claim_event("survivor", max_attempts=3) is None
    assert db.get_incident(incident_id)["state"] == "failed"
    with db.engine.connect() as connection:
        status = connection.execute(
            text("SELECT status FROM event_deliveries WHERE incident_id = :i"), {"i": incident_id}
        ).scalar_one()
    assert status == "dead"


def test_concurrent_approval_requests_over_http_create_one_ticket(live_api, replay_fixture):
    """Ten simultaneous approvals, shared and distinct keys: all 200, one ticket, every round."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    url, settings, db = live_api
    first = submit(replay_fixture, settings, url)["incident"]
    for round_number in range(5):
        incident_id = first["id"]
        if round_number:  # more incidents on the same evidence, so each round races afresh
            incident_id = db.ingest_event(
                delivery_key=f"event:approval-round-{round_number}",
                evidence_artifact_id=first["evidence_artifact_id"],
                prediction=first["prediction"],
                evidence_version=first["evidence_version"],
                model_version=first["model_version"],
                graph_version=first["graph_version"],
                prompt_version=first["prompt_version"],
            )[0]["id"]
        db.save_report(
            incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
        )
        barrier = Barrier(10)

        def approve(
            index: int,
            incident_id: str = incident_id,
            barrier: Barrier = barrier,
            round_number: int = round_number,
        ):
            barrier.wait(timeout=30)
            key = (
                f"approval:shared{round_number:03d}"
                if index < 5
                else f"approval:distinct{round_number:03d}{index:03d}"
            )
            return httpx.post(
                f"{url}/v1/incidents/{incident_id}/approve",
                json={"report_revision": 1, "action": "create_internal_ticket"},
                headers={
                    "Authorization": f"Bearer {settings.reviewer_token}",
                    "Idempotency-Key": key,
                },
                timeout=30,
            )

        with ThreadPoolExecutor(max_workers=10) as pool:
            responses = list(pool.map(approve, range(10)))

        # An approval of a revision that already has a ticket answers 200 with that ticket.
        assert [r.status_code for r in responses] == [200] * 10, [r.text for r in responses]
        assert [r.json()["created"] for r in responses].count(True) == 1
        assert len({r.json()["ticket"]["id"] for r in responses}) == 1
        with db.engine.connect() as connection:
            count = connection.execute(
                text("SELECT count(*) FROM tickets WHERE incident_id = :i"), {"i": incident_id}
            ).scalar_one()
        assert count == 1


@pytest.mark.parametrize(("key_length", "status"), [(193, 200), (194, 422), (200, 422)])
def test_long_approval_keys_are_a_client_error_not_a_database_outage(
    live_api, replay_fixture, key_length, status
):
    """A 200-character key used to reach PostgreSQL and come back as 503."""
    url, settings, db = live_api
    incident_id = submit(replay_fixture, settings, url)["incident"]["id"]
    db.save_report(
        incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    response = httpx.post(
        f"{url}/v1/incidents/{incident_id}/approve",
        json={"report_revision": 1, "action": "create_internal_ticket"},
        headers={
            "Authorization": f"Bearer {settings.reviewer_token}",
            "Idempotency-Key": "k" * key_length,
        },
        timeout=30,
    )
    assert response.status_code == status, response.text


def test_live_api_over_real_http_rejects_a_non_finite_score_with_a_422_and_a_huge_body_with_a_413(
    live_api,
):
    """Over a real socket and PostgreSQL: a NaN used to be a 500 and a body had no size limit."""
    url, settings, _ = live_api
    headers = {
        "Authorization": f"Bearer {settings.producer_token}",
        "Content-Type": "application/json",
        "Idempotency-Key": "event:live-nan-0001",
    }
    body = (
        '{"evidence_artifact_id":"art_00000000000000000000000000000000","prediction":'
        '{"score":NaN,"threshold":0.5,"decision":"abnormal","evaluation_scope":"live"},'
        '"evidence_version":"e","model_version":"m","graph_version":"g","prompt_version":"p"}'
    )
    nan = httpx.post(f"{url}/v1/events", content=body, headers=headers)
    assert nan.status_code == 422 and "NaN" not in nan.text
    huge = httpx.post(f"{url}/v1/events", content=b" " * (3 * 1024 * 1024), headers=headers)
    assert huge.status_code == 413
    assert httpx.post(f"{url}/v1/events", content=b"{bad").status_code == 401


@pytest.mark.parametrize(
    ("revision", "status"), [(2_147_483_647, 404), (2_147_483_648, 422), (10**30, 422)]
)
def test_a_report_revision_beyond_postgres_integers_is_refused_not_a_server_error(
    live_api, revision, status
):
    url, settings, _ = live_api
    response = httpx.post(
        f"{url}/v1/incidents/{uuid4()}/approve",
        headers={
            "Authorization": f"Bearer {settings.reviewer_token}",
            "Idempotency-Key": "approve:huge-revision",
        },
        json={"report_revision": revision, "action": "create_internal_ticket"},
        timeout=10,
    )
    assert response.status_code == status, response.text


def test_an_incident_is_investigated_again_under_upgraded_graph_and_prompt_versions(
    live_api, replay_fixture, serve_app
):
    """Copying the incident's versions made every new revision unrunnable after an upgrade."""
    url, settings, db = live_api
    incident_id = submit(replay_fixture, settings, url)["incident"]["id"]
    upgraded = {"graph_version": "fabguard-graph-v2", "prompt_version": "fabguard-report-v2"}
    analyst = {settings.analyst_token: Principal("analyst", frozenset({"analyst"}))}
    with pooled_postgres_saver(settings.checkpoint_url) as saver:
        graph = build_langgraph(
            InvestigationGraph(
                postgres_retriever(settings.database_url), LocalTemplateLLM(), adaptive=False
            ),
            checkpointer=saver,
        )
        before = RuntimeGraphRunner(
            db, graph, graph_version=settings.graph_version, prompt_version=settings.prompt_version
        )
        assert InvestigationWorker(db, before).run_once().outcome == "completed"

        with serve_app(create_app(db, api_keys=analyst, **upgraded)) as upgraded_url:
            response = httpx.post(
                f"{upgraded_url}/v1/incidents/{incident_id}/investigations",
                headers={
                    "Authorization": f"Bearer {settings.analyst_token}",
                    "Idempotency-Key": "analyst:after-upgrade",
                },
                timeout=10,
            )
        assert response.status_code == 202, response.text
        after = RuntimeGraphRunner(db, graph, **upgraded)
        assert InvestigationWorker(db, after).run_once().outcome == "completed"

    incident = db.get_incident(incident_id)
    assert [report["revision"] for report in incident["reports"]] == [1, 2]
    first, second = incident["investigations"]
    assert {key: second[key] for key in upgraded} == upgraded
    assert first["prompt_version"] == incident["prompt_version"] == settings.prompt_version
    assert second["model_version"] == first["model_version"]

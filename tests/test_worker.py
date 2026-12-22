from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import timedelta
from pathlib import Path

import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select
from sqlalchemy.exc import OperationalError, ProgrammingError

from fabguard.graph import InvestigationGraph, build_langgraph
from fabguard.llm import (
    LocalTemplateLLM,
    ProviderConfigurationError,
    ScriptedLLM,
    TransientLLMError,
)
from fabguard.retrieval import InMemoryRetriever, Passage
from fabguard.storage import Database, LeaseLost, event_deliveries, utcnow
from fabguard.worker import (
    InvestigationWorker,
    RuntimeGraphRunner,
    ShutdownSignal,
    WorkerResult,
    run_loop,
)


def setup_db(tmp_path: Path) -> tuple[Database, str]:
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


def test_worker_processes_and_completes_delivery(tmp_path: Path):
    db, incident_id = setup_db(tmp_path)
    calls = []

    def runner(incident, investigation, *, ensure_owned):
        calls.append(investigation["thread_id"])
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="ready",
            content={},
            ticket_draft={"title": "Inspect"},
        )

    result = InvestigationWorker(db, runner, worker_id="worker-1").run_once()
    assert result.outcome == "completed" and result.incident_id == incident_id
    assert calls == [incident_id]
    assert InvestigationWorker(db, runner, worker_id="worker-1").run_once().outcome == "idle"


def test_failed_run_is_reclaimed_and_resumes_same_revision(tmp_path: Path):
    db, incident_id = setup_db(tmp_path)
    calls = []

    def runner(incident, investigation, *, ensure_owned):
        calls.append(investigation["thread_id"])
        if len(calls) == 1:
            raise RuntimeError("provider unavailable")
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="ready",
            content={},
            ticket_draft={"title": "Inspect"},
        )

    worker = InvestigationWorker(db, runner, worker_id="worker-1")
    assert worker.run_once().outcome == "failed"
    assert worker.run_once().outcome == "completed"
    assert calls == [incident_id, incident_id]


def test_each_delivery_targets_its_own_revision(tmp_path: Path):
    db, incident_id = setup_db(tmp_path)
    calls = []

    def runner(incident, investigation, *, ensure_owned):
        calls.append(investigation["revision"])
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="ready",
            content={},
            ticket_draft={"title": "Inspect"},
        )

    worker = InvestigationWorker(db, runner, worker_id="worker-1")
    assert worker.run_once().outcome == "completed"
    # A new revision can only be requested once the previous one has finished.
    second, _ = db.request_investigation(incident_id, request_key="worker:revision2")
    assert worker.run_once().outcome == "completed"
    assert calls == [1, second["revision"]]


def test_saved_report_is_not_recomputed_after_delivery_failure(tmp_path: Path):
    db, incident_id = setup_db(tmp_path)
    claimed = db.claim_event("crashed-worker")
    assert claimed is not None
    investigation = db.resumable_investigation(incident_id, 1)
    db.mark_investigation_running(investigation["id"])
    db.save_report(
        incident_id, revision=1, status="ready", content={}, ticket_draft={"title": "Inspect"}
    )
    db.fail_event(claimed.id, "crashed-worker", "connection lost")

    def must_not_run(incident, revision, *, ensure_owned):
        raise AssertionError("completed graph revision was repeated")

    result = InvestigationWorker(db, must_not_run, worker_id="replacement-worker").run_once()
    assert result.outcome == "completed"


@pytest.fixture
def runtime_case(tmp_path: Path):
    return build_runtime_case(tmp_path)


def build_runtime_case(tmp_path: Path, change_artifact=None):
    """One ingested incident with its replay artifact; ``change_artifact`` edits the file first."""
    artifact_root = tmp_path / "artifacts"
    artifact_root.mkdir()
    db = Database(f"sqlite:///{tmp_path / 'runtime.db'}", artifact_root=artifact_root)
    db.create_schema_for_tests()
    replay = {
        "prediction": {
            "score": 0.8,
            "threshold": 0.6,
            "decision": "abnormal",
            "selected_window_index": 0,
        },
        "windows": [
            {
                "start_sample": 0,
                "end_sample": 100,
                "vibration_features": {"rms": 2.5},
                "audio_features": {"rms": 1.1},
            }
        ],
        "quality": {
            "vibration": {"is_usable": True, "issues": []},
            "audio": {"is_usable": True, "issues": []},
        },
        "sample_rate_hz": 100,
        "feature_policy": "fusion",
        "preprocessing_version": "features-v1",
        "model_version": "model-v1",
        "evaluation_scope": "test scope",
    }
    if change_artifact is not None:
        change_artifact(replay)
    artifact_path = artifact_root / "replay.json"
    artifact_path.write_text(json.dumps(replay))
    artifact_id = db.register_artifact(
        artifact_key="runtime:artifact",
        path=artifact_path,
        sha256=hashlib.sha256(artifact_path.read_bytes()).hexdigest(),
    )
    incident, _ = db.ingest_event(
        delivery_key="runtime:event",
        evidence_artifact_id=artifact_id,
        prediction={
            "score": 0.8,
            "threshold": 0.6,
            "decision": "abnormal",
            "evaluation_scope": "test scope",
        },
        evidence_version="features-v1",
        model_version="model-v1",
        graph_version="graph-v1",
        prompt_version="prompt-v1",
    )
    passage = Passage(
        source_id="guide",
        passage_id="guide:p1",
        title="Bearing anomaly inspection guidance",
        text="Inspection should preserve safety controls and compare operating conditions.",
        section="Inspection",
        applicability=("general",),
    )
    return db, incident, passage


def test_runtime_runner_turns_replay_artifact_into_verified_report(runtime_case):
    db, incident, passage = runtime_case
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), LocalTemplateLLM(), adaptive=False),
        checkpointer=InMemorySaver(),
    )
    result = InvestigationWorker(
        db, RuntimeGraphRunner(db, graph), worker_id="runtime-worker"
    ).run_once()

    with db.engine.connect() as connection:
        failure = connection.exec_driver_sql(
            "SELECT last_error FROM event_deliveries WHERE incident_id = ?", (incident["id"],)
        ).scalar_one()
    assert result.outcome == "completed", failure
    saved = db.get_incident(incident["id"])["reports"][0]
    assert saved["status"] == "ready"
    assert saved["content"]["trace"][-2:] == ["verifier", "review"]


def _last_error(db: Database, incident_id: str) -> str:
    with db.engine.connect() as connection:
        return connection.exec_driver_sql(
            "SELECT last_error FROM event_deliveries WHERE incident_id = ?", (incident_id,)
        ).scalar_one()


def _set(*path_and_value):
    """An artifact edit: ``_set("a", "b", 1)`` sets ``replay["a"]["b"] = 1``."""
    *path, value = path_and_value

    def change(replay):
        target = replay
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return change


@pytest.mark.parametrize(
    ("change_artifact", "runner_options", "expected"),
    [
        (_set("model_version", "model-v2"), {}, "artifact model version does not match"),
        (
            _set("preprocessing_version", "features-v2"),
            {},
            "artifact evidence version does not match",
        ),
        (None, {"graph_version": "graph-v2"}, "pinned graph version is not available"),
        (None, {"prompt_version": "prompt-v2"}, "pinned prompt version is not available"),
        (_set("prediction", "score", 0.9), {}, "artifact prediction score does not match"),
        (
            _set("prediction", "threshold", 0.7),
            {},
            "artifact prediction threshold does not match",
        ),
        (
            _set("prediction", "decision", "normal"),
            {},
            "artifact prediction decision does not match",
        ),
        (_set("evaluation_scope", "another scope"), {}, "artifact evaluation scope does not match"),
        (_set("prediction", "selected_window_index", 1), {}, "selected window index is outside"),
        (_set("prediction", "selected_window_index", -1), {}, "selected window index is outside"),
        (_set("prediction", "selected_window_index", "0"), {}, "selected window index is outside"),
        (_set("windows", 0, "anomaly_score", 0.2), {}, "selected window does not match"),
        (_set("windows", 0, "threshold", 0.9), {}, "selected window does not match"),
    ],
    ids=[
        "model version",
        "evidence version",
        "graph version",
        "prompt version",
        "score",
        "threshold",
        "decision",
        "evaluation scope",
        "window index past the end",
        "negative window index",
        "window index of the wrong type",
        "window score",
        "window threshold",
    ],
)
def test_an_artifact_that_disagrees_with_its_event_is_not_investigated(
    tmp_path, change_artifact, runner_options, expected
):
    """The API stores the artifact as opaque bytes, so these checks are the only guard."""
    db, incident, passage = build_runtime_case(tmp_path, change_artifact)
    llm = LocalTemplateLLM()
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), llm, adaptive=False),
        checkpointer=InMemorySaver(),
    )
    worker = InvestigationWorker(db, RuntimeGraphRunner(db, graph, **runner_options))

    assert worker.run_once().outcome == "failed"

    assert expected in _last_error(db, incident["id"])
    assert db.get_incident(incident["id"])["reports"] == []
    assert llm.usage.logical_calls == 0


def test_an_artifact_that_agrees_with_its_event_passes_every_check(tmp_path):
    """The control for the cases above: a window that repeats the prediction is accepted."""

    def change(replay):
        replay["windows"][0].update(anomaly_score=0.8, threshold=0.6)

    db, incident, passage = build_runtime_case(tmp_path, change)
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), LocalTemplateLLM(), adaptive=False),
        checkpointer=InMemorySaver(),
    )
    options = {"graph_version": "graph-v1", "prompt_version": "prompt-v1"}

    result = InvestigationWorker(db, RuntimeGraphRunner(db, graph, **options)).run_once()

    assert result.outcome == "completed", _last_error(db, incident["id"])


def test_a_checkpoint_made_from_other_evidence_is_not_resumed(runtime_case):
    """A resumed run must see the evidence its saved steps were computed from."""
    db, incident, passage = runtime_case
    saver = InMemorySaver()
    llm = LocalTemplateLLM()
    investigation = InvestigationGraph(InMemoryRetriever([passage]), llm, adaptive=False)
    paused = build_langgraph(investigation, checkpointer=saver, interrupt_after=("planner",))
    first = InvestigationWorker(db, RuntimeGraphRunner(db, paused)).run_once()
    assert first.outcome == "failed"
    calls_before = llm.usage.logical_calls

    graph = build_langgraph(investigation, checkpointer=saver)
    # The same revision, read with audio switched off: the evidence no longer matches.
    resumed = InvestigationWorker(db, RuntimeGraphRunner(db, graph, audio_enabled=False)).run_once()

    assert resumed.outcome == "failed"
    assert "checkpoint evidence does not match the pinned revision" in _last_error(
        db, incident["id"]
    )
    assert db.get_incident(incident["id"])["reports"] == []
    assert llm.usage.logical_calls == calls_before


def test_a_checkpoint_from_a_later_revision_is_not_overwritten(runtime_case):
    db, incident, passage = runtime_case
    saver = InMemorySaver()
    llm = LocalTemplateLLM()
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), llm, adaptive=False), checkpointer=saver
    )
    worker = InvestigationWorker(db, RuntimeGraphRunner(db, graph))
    first_revision = db.resumable_investigation(incident["id"], 1)
    assert worker.run_once().outcome == "completed"
    db.request_investigation(incident["id"], request_key="runtime:revision2")
    assert worker.run_once().outcome == "completed"
    calls_before = llm.usage.logical_calls

    with pytest.raises(ValueError, match="checkpoint has advanced beyond this investigation"):
        RuntimeGraphRunner(db, graph)(db.get_incident(incident["id"]), first_revision)

    assert llm.usage.logical_calls == calls_before


@pytest.mark.parametrize("crash_after", ["initial_retrieval", "planner", "verifier"])
def test_runtime_worker_resumes_saved_calls_after_restart(runtime_case, crash_after):
    db, incident, passage = runtime_case
    saver = InMemorySaver()

    class CountingRetriever(InMemoryRetriever):
        calls = 0

        def search(self, *args, **kwargs):
            self.calls += 1
            return super().search(*args, **kwargs)

    retriever = CountingRetriever([passage])
    llm = LocalTemplateLLM()
    investigation = InvestigationGraph(retriever, llm, adaptive=False)
    paused_graph = build_langgraph(
        investigation, checkpointer=saver, interrupt_after=(crash_after,)
    )
    first = InvestigationWorker(db, RuntimeGraphRunner(db, paused_graph)).run_once()
    if crash_after == "verifier":
        # The terminal checkpoint can already be published without invoking again.
        assert first.outcome == "completed"
    else:
        assert first.outcome == "failed"
        graph = build_langgraph(investigation, checkpointer=saver)
        restarted = InvestigationWorker(db, RuntimeGraphRunner(db, graph)).run_once()
        assert restarted.outcome == "completed"
    report = db.get_incident(incident["id"])["reports"][0]
    assert report["content"]["trace"].count("initial_retrieval") == 1
    assert llm.usage.logical_calls == 1
    assert retriever.calls == 1


def test_fresh_revision_resets_outputs_and_call_budgets(runtime_case):
    db, incident, passage = runtime_case
    llm = LocalTemplateLLM()
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), llm, adaptive=False),
        checkpointer=InMemorySaver(),
    )
    worker = InvestigationWorker(db, RuntimeGraphRunner(db, graph))
    assert worker.run_once().outcome == "completed"
    db.request_investigation(incident["id"], request_key="runtime:revision2")
    assert worker.run_once().outcome == "completed"
    reports = db.get_incident(incident["id"])["reports"]
    assert [item["revision"] for item in reports] == [1, 2]
    assert reports[0]["content"]["trace"] == reports[1]["content"]["trace"]
    assert all(item["content"]["llm_call_count"] == 1 for item in reports)
    assert llm.usage.logical_calls == 2


def test_lost_ownership_stops_before_publishing_report(runtime_case):
    db, incident, passage = runtime_case

    class LosingLLM(LocalTemplateLLM):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            with db.engine.begin() as connection:
                connection.exec_driver_sql(
                    "UPDATE event_deliveries SET lease_owner = 'replacement'"
                )
            return result

    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), LosingLLM(), adaptive=False),
        checkpointer=InMemorySaver(),
    )
    result = InvestigationWorker(db, RuntimeGraphRunner(db, graph)).run_once()
    assert result.outcome == "lease_lost"
    assert db.get_incident(incident["id"])["reports"] == []


def test_lost_ownership_stops_the_report_of_an_already_finished_graph(runtime_case, monkeypatch):
    """Resuming a terminal checkpoint runs no node, so the check before the save is the only one."""
    db, incident, passage = runtime_case
    llm = LocalTemplateLLM()
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), llm, adaptive=False),
        checkpointer=InMemorySaver(),
    )
    runner = RuntimeGraphRunner(db, graph)
    investigation = db.resumable_investigation(incident["id"], 1)
    saved: list[int] = []

    def crash(incident_id, *, revision, **report):
        saved.append(revision)
        raise ConnectionError("lost before the report was saved")

    monkeypatch.setattr(db, "save_report", crash)
    with pytest.raises(ConnectionError):
        runner(db.get_incident(incident["id"]), investigation)

    def not_ours(*, interruptible: bool = True):
        raise LeaseLost("another worker owns the delivery")

    with pytest.raises(LeaseLost):
        runner(db.get_incident(incident["id"]), investigation, ensure_owned=not_ours)

    assert saved == [1]  # only the first attempt got as far as the save
    assert llm.usage.logical_calls == 1


def test_shutdown_during_a_provider_call_keeps_that_call(runtime_case):
    """Grace running out mid-call must stop before the next node, not discard the finished one."""
    db, incident, passage = runtime_case
    shutdown = ShutdownSignal(grace_seconds=0)

    class StoppingLLM(LocalTemplateLLM):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            shutdown.request()  # SIGTERM lands while the provider call is in flight
            return result

    llm = StoppingLLM()
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), llm, adaptive=False),
        checkpointer=InMemorySaver(),
    )
    stopped = InvestigationWorker(db, RuntimeGraphRunner(db, graph), shutdown=shutdown).run_once()
    assert stopped.outcome == "released"
    assert db.get_incident(incident["id"])["reports"] == []

    resumed = InvestigationWorker(db, RuntimeGraphRunner(db, graph)).run_once()
    assert resumed.outcome == "completed"
    assert llm.usage.logical_calls == 1
    report = db.get_incident(incident["id"])["reports"][0]
    assert report["content"]["llm_call_count"] == 1


def test_a_delivery_out_of_attempts_is_completed_when_its_report_was_already_saved(
    tmp_path, monkeypatch
):
    """The database drops between save_report and finish_event on the last allowed release."""
    db, incident_id = setup_db(tmp_path)

    def runner(incident, investigation, *, ensure_owned):
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="ready",
            content={},
            ticket_draft={"title": "Inspect"},
        )

    def database_gone(*args, **kwargs):
        raise OperationalError("UPDATE", {}, Exception("server closed the connection"))

    monkeypatch.setattr(db, "finish_event", database_gone)
    result = InvestigationWorker(db, runner, max_infrastructure_releases=1).run_once()

    assert result.outcome == "completed"
    assert delivery(db)["status"] == "completed"
    assert db.get_incident(incident_id)["state"] == "review"
    assert db.get_investigation_revision(incident_id, 1)["status"] == "completed"


def test_terminal_retry_budget_marks_incident_failed(tmp_path):
    db, incident_id = setup_db(tmp_path)

    def fail(incident, investigation, *, ensure_owned):
        raise RuntimeError("dependency unavailable")

    worker = InvestigationWorker(db, fail, max_attempts=1)
    assert worker.run_once().outcome == "failed"
    assert db.get_incident(incident_id)["state"] == "failed"
    assert worker.run_once().outcome == "idle"


def delivery(db: Database) -> dict:
    with db.engine.connect() as conn:
        return dict(conn.execute(select(event_deliveries)).mappings().one())


def test_provider_outage_is_retried_not_saved_as_insufficient_evidence(runtime_case):
    """A transient LLM failure must not become a permanent 'insufficient' report."""
    db, incident, passage = runtime_case
    healthy = LocalTemplateLLM()

    class FlakyLLM:
        usage = healthy.usage

        def __init__(self):
            self.calls = 0

        def complete(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise TransientLLMError("provider unavailable")
            return healthy.complete(**kwargs)

    llm = FlakyLLM()
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), llm, adaptive=False),
        checkpointer=InMemorySaver(),
    )
    worker = InvestigationWorker(db, RuntimeGraphRunner(db, graph), max_attempts=1)

    first = worker.run_once()
    assert first.outcome == "infrastructure_error"
    assert db.get_incident(incident["id"])["reports"] == []
    row = delivery(db)
    # Released, not failed: the single attempt allowed by max_attempts=1 is not spent.
    assert row["status"] == "pending" and row["attempts"] == 0

    assert worker.run_once().outcome == "completed"
    assert [r["status"] for r in db.get_incident(incident["id"])["reports"]] == ["ready"]


def test_domain_failure_still_fails_closed_as_a_report(runtime_case):
    db, incident, passage = runtime_case
    graph = build_langgraph(
        InvestigationGraph(
            InMemoryRetriever([passage]), ScriptedLLM([RuntimeError("bad output")]), adaptive=False
        ),
        checkpointer=InMemorySaver(),
    )
    assert InvestigationWorker(db, RuntimeGraphRunner(db, graph)).run_once().outcome == "completed"
    assert db.get_incident(incident["id"])["reports"][0]["status"] == "insufficient_evidence"


@pytest.mark.parametrize(
    "error",
    [
        psycopg.OperationalError("the connection is closed"),
        psycopg.errors.AdminShutdown("terminating connection due to administrator command"),
        OperationalError("SELECT 1", {}, Exception("server closed the connection")),
    ],
)
def test_connection_errors_do_not_spend_an_attempt(tmp_path, error):
    """A Postgres restart used to burn all attempts in milliseconds."""
    db, incident_id = setup_db(tmp_path)

    def broken(incident, investigation, *, ensure_owned):
        raise error

    worker = InvestigationWorker(db, broken, max_attempts=1, infrastructure_delay_seconds=60)
    result = worker.run_once()
    assert result.outcome == "infrastructure_error"
    row = delivery(db)
    assert row["status"] == "pending" and row["attempts"] == 0
    assert row["available_at"] is not None
    assert db.get_incident(incident_id)["state"] != "failed"
    assert worker.run_once().outcome == "idle"  # backing off, not hammering


def test_failed_attempt_backs_off_before_the_next_claim(tmp_path):
    db, _ = setup_db(tmp_path)

    def broken(incident, investigation, *, ensure_owned):
        raise RuntimeError("bad input")

    worker = InvestigationWorker(db, broken, retry_backoff_seconds=30)
    assert worker.run_once().outcome == "failed"
    assert worker.run_once().outcome == "idle"


def test_failed_attempt_logs_message_and_traceback(tmp_path, caplog):
    """The cause used to reach only the database."""
    db, incident_id = setup_db(tmp_path)

    def broken(incident, investigation, *, ensure_owned):
        raise RuntimeError("provider said no: detail-1234")

    with caplog.at_level(logging.WARNING, logger="fabguard.worker"):
        InvestigationWorker(db, broken).run_once()
    record = next(r for r in caplog.records if r.getMessage() == "investigation attempt failed")
    assert record.exc_info and "detail-1234" in str(record.exc_info[1])
    assert record.incident_id == incident_id and "detail-1234" in record.error_message


def test_contended_incident_is_released_with_a_delay(tmp_path):
    """A contended oldest delivery used to be re-claimed in a tight loop."""
    db, incident_id = setup_db(tmp_path)
    worker = InvestigationWorker(
        db, lambda *a, **k: None, worker_id="worker-b", contended_delay_seconds=30
    )
    with db.incident_lock(incident_id) as held:
        assert held is not None
        assert worker.run_once().outcome == "contended"
    row = delivery(db)
    assert row["status"] == "pending" and row["attempts"] == 0 and row["available_at"]
    assert worker.run_once().outcome == "idle"


class RecordingShutdown(ShutdownSignal):
    def __init__(self):
        super().__init__(grace_seconds=1)
        self.waits: list[float] = []

    def wait(self, timeout: float) -> bool:
        self.waits.append(timeout)
        return super().wait(timeout)


class ScriptedWorker:
    def __init__(self, outcomes, shutdown):
        self.outcomes = list(outcomes)
        self.shutdown = shutdown

    def run_once(self):
        outcome = self.outcomes.pop(0)
        if not self.outcomes:
            self.shutdown.request()
        return WorkerResult(outcome)


@pytest.mark.parametrize("outcome", ["failed", "contended", "lease_lost", "dead", "idle"])
def test_loop_pauses_after_every_outcome_except_completed(outcome):
    shutdown = RecordingShutdown()
    worker = ScriptedWorker(["completed", outcome], shutdown)
    code = run_loop(worker, shutdown, poll_seconds=1.0, once=False, emit=lambda _: None)
    assert code == 0
    assert len(shutdown.waits) == 1 and shutdown.waits[0] >= 1.0


class Clock:
    """A clock that moves only when the loop pauses, by the length of the pause."""

    def __init__(self, shutdown):
        self.now = 0.0

        def waiting(seconds):
            shutdown.waits.append(seconds)
            self.now += seconds
            return shutdown.requested

        shutdown.wait = waiting

    def __call__(self):
        return self.now


def test_loop_keeps_retrying_through_an_outage_shorter_than_the_limit():
    """A database restart or failover must not cost a process restart."""
    shutdown = RecordingShutdown()
    worker = ScriptedWorker(["infrastructure_error"] * 20 + ["completed", "idle"], shutdown)
    clock = Clock(shutdown)

    code = run_loop(
        worker,
        shutdown,
        poll_seconds=1.0,
        once=False,
        emit=lambda _: None,
        max_outage_seconds=300.0,
        monotonic=clock,
    )

    assert code == 0 and worker.outcomes == []
    outage_waits = shutdown.waits[:20]
    assert outage_waits[0] < outage_waits[1] < outage_waits[2]  # backs off
    assert max(outage_waits) <= 10.0 * 1.25  # but stays close enough to notice the recovery
    assert clock.now < 300.0


def test_loop_exits_nonzero_when_the_outage_outlasts_the_limit():
    shutdown = RecordingShutdown()
    worker = ScriptedWorker(["infrastructure_error"] * 100, shutdown)
    clock = Clock(shutdown)

    code = run_loop(
        worker,
        shutdown,
        poll_seconds=1.0,
        once=False,
        emit=lambda _: None,
        max_outage_seconds=60.0,
        monotonic=clock,
    )

    assert code == 1
    assert 60.0 <= clock.now < 60.0 + 10.0 * 1.25
    assert worker.outcomes  # stopped at the limit, did not keep going


def test_the_outage_limit_restarts_after_a_good_poll():
    """Two outages with work between them are not one long outage."""
    shutdown = RecordingShutdown()
    outage = ["infrastructure_error"] * 6
    worker = ScriptedWorker([*outage, "completed", *outage, "idle"], shutdown)
    clock = Clock(shutdown)

    code = run_loop(
        worker,
        shutdown,
        poll_seconds=1.0,
        once=False,
        emit=lambda _: None,
        max_outage_seconds=60.0,
        monotonic=clock,
    )

    assert code == 0 and clock.now > 60.0


def test_once_exits_nonzero_on_the_first_infrastructure_error():
    shutdown = RecordingShutdown()
    worker = ScriptedWorker(["infrastructure_error", "idle"], shutdown)

    code = run_loop(worker, shutdown, poll_seconds=1.0, once=True, emit=lambda _: None)

    assert code == 1 and worker.outcomes == ["idle"]


def test_claim_failure_is_an_infrastructure_error_not_a_crash(tmp_path):
    db, _ = setup_db(tmp_path)

    def refuse(*args, **kwargs):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    db.claim_event = refuse  # type: ignore[method-assign]
    assert InvestigationWorker(db, lambda *a, **k: None).run_once().outcome == (
        "infrastructure_error"
    )


def test_heartbeat_is_beaten_at_every_ownership_check(tmp_path):
    db, _ = setup_db(tmp_path)
    beats = []

    def runner(incident, investigation, *, ensure_owned):
        before = len(beats)
        ensure_owned()
        assert len(beats) == before + 1
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="ready",
            content={},
            ticket_draft={"title": "Inspect"},
        )

    worker = InvestigationWorker(db, runner, heartbeat=lambda: beats.append(1))
    assert worker.run_once().outcome == "completed"


def test_exhausted_attempts_dead_letter_the_delivery_and_fail_the_revision(tmp_path):
    db, incident_id = setup_db(tmp_path)

    def broken(incident, investigation, *, ensure_owned):
        raise RuntimeError("bad input")

    assert InvestigationWorker(db, broken, max_attempts=1).run_once().outcome == "failed"
    assert delivery(db)["status"] == "dead"
    assert db.get_investigation_revision(incident_id, 1)["status"] == "failed"
    assert db.get_incident(incident_id)["state"] == "failed"


def test_database_loss_while_recording_a_failure_is_an_infrastructure_error(tmp_path, monkeypatch):
    """The failure bookkeeping used to escape run_once and kill the process with a traceback."""
    db, _ = setup_db(tmp_path)

    def broken(incident, investigation, *, ensure_owned):
        raise ValueError("bad output")

    def database_gone(*args, **kwargs):
        raise OperationalError("UPDATE", {}, Exception("server closed the connection"))

    monkeypatch.setattr(db, "fail_event", database_gone)
    result = InvestigationWorker(db, broken).run_once()
    assert result.outcome == "infrastructure_error"
    # Nothing was recorded; the lease expiry is what returns the delivery to the queue.
    assert delivery(db)["status"] == "leased"


def test_database_loss_while_releasing_on_shutdown_is_an_infrastructure_error(
    tmp_path, monkeypatch
):
    db, _ = setup_db(tmp_path)
    shutdown = ShutdownSignal(grace_seconds=0)
    shutdown.request()

    def runner(incident, investigation, *, ensure_owned):
        ensure_owned()  # the grace period is over, so this raises ShutdownRequested

    def database_gone(*args, **kwargs):
        raise psycopg.OperationalError("the connection is closed")

    monkeypatch.setattr(db, "release_event", database_gone)
    result = InvestigationWorker(db, runner, shutdown=shutdown).run_once()
    assert result.outcome == "infrastructure_error"


def test_a_non_infrastructure_bookkeeping_bug_is_not_swallowed(tmp_path, monkeypatch):
    db, _ = setup_db(tmp_path)

    def broken(incident, investigation, *, ensure_owned):
        raise ValueError("bad output")

    def bug(*args, **kwargs):
        raise KeyError("programming error")

    monkeypatch.setattr(db, "fail_event", bug)
    with pytest.raises(KeyError):
        InvestigationWorker(db, broken).run_once()


def test_rejected_provider_credentials_are_released_with_a_long_delay_not_reported(runtime_case):
    """A bad or expired API key must not turn every incident into 'insufficient evidence'."""
    db, incident, passage = runtime_case

    class RejectedLLM:
        usage = LocalTemplateLLM().usage

        def complete(self, **kwargs):
            raise ProviderConfigurationError("provider returned HTTP 401")

    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), RejectedLLM(), adaptive=False),
        checkpointer=InMemorySaver(),
    )
    worker = InvestigationWorker(
        db,
        RuntimeGraphRunner(db, graph),
        max_attempts=1,
        infrastructure_delay_seconds=15,
        configuration_delay_seconds=300,
    )
    assert worker.run_once().outcome == "infrastructure_error"
    assert db.get_incident(incident["id"])["reports"] == []
    row = delivery(db)
    assert row["status"] == "pending" and row["attempts"] == 0
    assert "ProviderConfigurationError" in row["last_error"]
    # Held back for the configuration delay, not the short infrastructure one.
    assert row["available_at"].replace(tzinfo=None) - utcnow().replace(tzinfo=None) > timedelta(
        seconds=200
    )
    assert db.get_incident(incident["id"])["state"] != "failed"


@pytest.mark.parametrize("code", [400, 422])
def test_a_provider_400_is_released_and_dead_lettered_not_saved_as_a_report(
    runtime_case, monkeypatch, code
):
    """A model without json_schema support answers 400 on every call, so it is an operator fault."""
    import io
    import urllib.error

    from fabguard import llm
    from fabguard.llm import OpenAICompatibleLLM

    def reject(*args, **kwargs):
        raise urllib.error.HTTPError("http://127.0.0.1/v1", code, "bad", {}, io.BytesIO(b"{}"))

    monkeypatch.setattr(llm._OPENER, "open", reject)
    db, incident, passage = runtime_case
    provider = OpenAICompatibleLLM(
        api_key="not-a-real-key", base_url="http://127.0.0.1:9/v1", model="no-schema-model"
    )
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), provider, adaptive=False),
        checkpointer=InMemorySaver(),
    )
    worker = InvestigationWorker(
        db,
        RuntimeGraphRunner(db, graph),
        max_infrastructure_releases=2,
        infrastructure_delay_seconds=0,
        configuration_delay_seconds=0,
    )

    assert worker.run_once().outcome == "infrastructure_error"
    row = delivery(db)
    assert row["status"] == "pending" and row["attempts"] == 0
    assert f"HTTP {code}" in row["last_error"] and "ProviderConfigurationError" in row["last_error"]
    assert db.get_incident(incident["id"])["reports"] == []

    assert worker.run_once().outcome == "failed"
    row = delivery(db)
    assert row["status"] == "dead" and row["infrastructure_releases"] == 2
    assert db.get_incident(incident["id"])["reports"] == []
    assert db.get_incident(incident["id"])["state"] == "failed"


@pytest.mark.parametrize(
    "error",
    [
        psycopg.errors.UndefinedTable('relation "corpus_passages" does not exist'),
        psycopg.errors.InsufficientPrivilege("permission denied for table corpus_passages"),
        ProgrammingError("SELECT", {}, psycopg.errors.UndefinedColumn("column does not exist")),
    ],
)
def test_a_schema_or_grant_error_in_retrieval_is_not_saved_as_a_report(runtime_case, error):
    """A missing migration or grant fails every incident alike; it is not this one's answer."""
    db, incident, passage = runtime_case

    class BrokenRetriever(InMemoryRetriever):
        def search(self, *args, **kwargs):
            raise error

    graph = build_langgraph(
        InvestigationGraph(BrokenRetriever([passage]), LocalTemplateLLM(), adaptive=False),
        checkpointer=InMemorySaver(),
    )
    worker = InvestigationWorker(
        db,
        RuntimeGraphRunner(db, graph),
        infrastructure_delay_seconds=15,
        configuration_delay_seconds=300,
    )
    assert worker.run_once().outcome == "infrastructure_error"
    assert db.get_incident(incident["id"])["reports"] == []
    row = delivery(db)
    assert row["status"] == "pending" and row["attempts"] == 0
    assert row["available_at"].replace(tzinfo=None) - utcnow().replace(tzinfo=None) > timedelta(
        seconds=200
    )


def test_each_ownership_check_renews_the_lease_so_slow_nodes_do_not_lose_it(tmp_path):
    """A node that starts just before the deadline used to outlive a never-renewed lease."""
    db, _ = setup_db(tmp_path)
    expiries = []

    def runner(incident, investigation, *, ensure_owned):
        for _ in range(2):
            ensure_owned()
            expiries.append(delivery(db)["lease_expires_at"])
            time.sleep(0.01)
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="ready",
            content={},
            ticket_draft={"title": "Inspect"},
        )

    worker = InvestigationWorker(db, runner, lease_seconds=600)
    assert worker.run_once().outcome == "completed"
    assert expiries[1] > expiries[0]


def test_a_delivery_that_keeps_hitting_a_provider_failure_is_dead_lettered(tmp_path: Path):
    """Refunded attempts used to make a persistent 5xx a retry loop with no end."""
    db, incident_id = setup_db(tmp_path)

    def always_down(incident, investigation, *, ensure_owned):
        raise TransientLLMError("provider returned HTTP 503")

    worker = InvestigationWorker(db, always_down, max_infrastructure_releases=3)
    outcomes = [worker.run_once().outcome for _ in range(3)]

    assert outcomes == ["infrastructure_error", "infrastructure_error", "failed"]
    row = delivery(db)
    assert row["status"] == "dead" and row["infrastructure_releases"] == 3
    assert "infrastructure errors" in row["last_error"] and "HTTP 503" in row["last_error"]
    assert db.get_incident(incident_id)["state"] == "failed"
    assert db.get_investigation_revision(incident_id, 1)["status"] == "failed"
    assert worker.run_once().outcome == "idle"


def test_the_worker_counts_the_dead_letter_as_a_dead_delivery(tmp_path: Path):
    from fabguard.observability import WorkerMetrics

    db, _ = setup_db(tmp_path)
    metrics = WorkerMetrics()

    def always_down(incident, investigation, *, ensure_owned):
        raise TransientLLMError("provider returned HTTP 503")

    worker = InvestigationWorker(db, always_down, metrics=metrics, max_infrastructure_releases=1)
    assert worker.run_once().outcome == "failed"
    assert metrics.investigations.labels("dead")._value.get() == 1


def test_worker_reports_lease_lost_when_the_incident_lock_connection_dies_before_completion(
    postgres_runtime,
):
    """The advisory lock lives and dies with its connection; the last check must notice."""
    import psycopg

    settings, db = postgres_runtime
    path = db.artifact_root / "evidence"
    path.parent.mkdir(parents=True, exist_ok=True)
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

    def kill_lock_holder_then_finish(incident, investigation, *, ensure_owned):
        admin_url = settings.checkpoint_url
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_locks "
                "WHERE locktype = 'advisory' AND granted AND pid <> pg_backend_pid()"
            )
        db.save_report(
            incident["id"],
            revision=investigation["revision"],
            status="ready",
            content={},
            ticket_draft={"title": "Inspect"},
        )

    worker = InvestigationWorker(db, kill_lock_holder_then_finish, worker_id="worker-1")
    result = worker.run_once()

    assert result.outcome == "lease_lost"
    with db.engine.connect() as conn:
        row = dict(conn.execute(select(event_deliveries)).mappings().one())
    # Not published as finished: the lease expires and another worker confirms the saved report.
    assert row["status"] == "leased"
    assert db.get_incident(incident["id"])["reports"][0]["status"] == "ready"

from __future__ import annotations

import os
from uuid import uuid4

import pytest

from fabguard.graph import (
    InvestigationGraph,
    InvestigationInput,
    QualityStatus,
    TelemetryEvidence,
    build_langgraph,
    pooled_postgres_saver,
    postgres_saver_factory,
)
from fabguard.llm import LocalTemplateLLM
from fabguard.retrieval import InMemoryRetriever, Passage


@pytest.mark.skipif(
    not os.getenv("FABGUARD_TEST_POSTGRES_URL"),
    reason="set FABGUARD_TEST_POSTGRES_URL to run PostgreSQL checkpoint recovery coverage",
)
def test_postgres_checkpoint_resumes_after_saved_retrieval():
    evidence = InvestigationInput(
        incident_id=uuid4(),
        quality=QualityStatus(valid=True),
        telemetry=TelemetryEvidence(
            artifact_id="artifact.recovery",
            window_start_seconds=0,
            window_end_seconds=1,
            features={"rms": 1.5},
            preprocessing_version="features-v1",
            model_version="model-v1",
            anomaly_score=0.8,
            threshold=0.6,
            abnormal=True,
            evaluation_scope="workflow recovery test",
        ),
        initial_query="bearing vibration inspection guidance",
    )
    passage = Passage(
        source_id="guide",
        passage_id="guide:p1",
        title="Bearing inspection guidance",
        section="Inspection",
        text="Inspect bearing mounting and lubrication after elevated vibration.",
        applicability=("general",),
    )
    configuration = {
        "configurable": {"thread_id": str(evidence.incident_id), "checkpoint_ns": "recovery"},
        "recursion_limit": 20,
    }
    with postgres_saver_factory(os.environ["FABGUARD_TEST_POSTGRES_URL"]) as saver:
        saver.setup()
        graph = build_langgraph(
            InvestigationGraph(InMemoryRetriever([passage]), LocalTemplateLLM()),
            checkpointer=saver,
            interrupt_after=("initial_retrieval",),
        )
        paused = graph.invoke(
            {"request": evidence.model_dump(mode="json")}, config=configuration, durability="sync"
        )
        # This recovery fixture contains no usable audio evidence, so the optional
        # audio node must be skipped before the durable retrieval checkpoint.
        assert paused["trace"] == ["quality", "telemetry", "initial_retrieval"]

        completed = graph.invoke(None, config=configuration, durability="sync")

    assert completed["trace"].count("initial_retrieval") == 1
    assert completed["trace"][-2:] == ["verifier", "review"]
    assert completed["result"]["retrieval_count"] == 1
    assert completed["result"]["llm_call_count"] == 1


def _kill_other_backends(url: str) -> None:
    import psycopg

    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = current_database() AND pid <> pg_backend_pid()"
        )


@pytest.mark.skipif(
    not os.getenv("FABGUARD_TEST_POSTGRES_URL"),
    reason="set FABGUARD_TEST_POSTGRES_URL to run PostgreSQL checkpoint recovery coverage",
)
def test_checkpointer_connection_survives_a_database_restart():
    """REL-2: a failover used to leave the worker's one saver connection dead for good."""
    from psycopg import OperationalError

    url = os.environ["FABGUARD_TEST_POSTGRES_URL"]
    config = {"configurable": {"thread_id": str(uuid4()), "checkpoint_ns": ""}}

    # The old behaviour, kept as a regression anchor for the failure this replaced.
    with postgres_saver_factory(url) as saver:
        saver.setup()
        saver.get_tuple(config)
        _kill_other_backends(url)
        with pytest.raises(OperationalError):
            saver.get_tuple(config)

    with pooled_postgres_saver(url) as saver:
        saver.setup()
        assert saver.get_tuple(config) is None
        _kill_other_backends(url)
        assert saver.get_tuple(config) is None  # reconnected transparently

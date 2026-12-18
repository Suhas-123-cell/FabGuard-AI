"""Run the real code paths as the three least-privilege PostgreSQL roles.

Every other PostgreSQL test connects as the owner, so a query that the grants in
``deploy/k8s/base/config/runtime_role.sql`` do not cover would pass there and fail in a deployment.
This module creates a throwaway database (the script hard-codes schema ``public``, so a schema is
not enough), initialises it as the owner, applies the unmodified script with ``psql`` under role
names that are unique to this run, and then drives the API, the worker and the UI's writes as the
api, worker and ui roles.

``psql`` 15 or later is needed (the script uses ``\\getenv``). ``FABGUARD_TEST_PSQL`` holds the
command, split like a shell line, for a ``psql`` that is not on PATH; ``make test-pg`` points it at
the throwaway container. ``FABGUARD_TEST_ROLE_SQL`` replaces the script path. With
``FABGUARD_TEST_POSTGRES_URL`` set but no usable ``psql``, the module is skipped, and fails when
``CI`` is set so that a runner without ``psql`` cannot go green by skipping it.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import make_url

from fabguard.api import Principal, create_app
from fabguard.config import RuntimeSettings
from fabguard.graph import InvestigationGraph, build_langgraph, pooled_postgres_saver
from fabguard.initialize import initialize_runtime
from fabguard.llm import LocalTemplateLLM
from fabguard.observability import WorkerMetrics
from fabguard.replay import register_and_submit
from fabguard.retrieval import postgres_retriever
from fabguard.storage import Database
from fabguard.worker import InvestigationWorker, RuntimeGraphRunner

ROLE_SQL = Path(
    os.getenv("FABGUARD_TEST_ROLE_SQL")
    or Path(__file__).parents[1] / "deploy/k8s/base/config/runtime_role.sql"
)
PRODUCER_TOKEN = "producer-roles-0123456789"
ANALYST_TOKEN = "analyst-roles-0123456789"
REVIEWER_TOKEN = "reviewer-roles-0123456789"


def _unavailable(reason: str) -> None:
    if os.getenv("CI"):
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


def _psql_command() -> list[str]:
    configured = os.getenv("FABGUARD_TEST_PSQL")
    command = shlex.split(configured) if configured else None
    if command is None and shutil.which("psql"):
        command = ["psql"]
    if command is None:
        _unavailable(
            "psql 15 or later is needed to apply runtime_role.sql: put it on PATH or set "
            "FABGUARD_TEST_PSQL (make test-pg does)"
        )
        raise AssertionError  # unreachable: _unavailable never returns
    version = subprocess.run(
        [*command, "--version"], capture_output=True, text=True, timeout=60, check=False
    )
    found = re.search(r"(\d+)\.\d+", version.stdout)
    if version.returncode != 0 or not found or int(found.group(1)) < 15:
        _unavailable(
            "psql 15 or later is needed (the script uses \\getenv); got "
            f"{version.stdout.strip()!r} {version.stderr.strip()!r}"
        )
    return command


@pytest.fixture(scope="module")
def roles(tmp_path_factory):
    owner_url = os.getenv("FABGUARD_TEST_POSTGRES_URL")
    if not owner_url:
        pytest.skip("set FABGUARD_TEST_POSTGRES_URL for real PostgreSQL end-to-end coverage")
    psql = _psql_command()

    suffix = uuid4().hex[:10]
    database = f"fabguard_roles_{suffix}"
    names = {kind: f"fgt_{kind}_{suffix}" for kind in ("api", "worker", "ui")}
    passwords = {kind: uuid4().hex for kind in names}
    base = make_url(owner_url)

    def url(user: str | None, password: str | None, driver: str) -> str:
        return base.set(
            drivername=driver,
            username=user or base.username,
            password=password or base.password,
            database=database,
        ).render_as_string(hide_password=False)

    owner_sqlalchemy = url(None, None, "postgresql+psycopg")
    owner_psycopg = url(None, None, "postgresql")
    created_database = False
    try:
        with psycopg.connect(owner_url, autocommit=True) as connection:
            connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
            created_database = True
        with psycopg.connect(owner_psycopg, autocommit=True) as connection:
            connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
        artifact_root = tmp_path_factory.mktemp("role-artifacts")
        initialize_runtime(
            RuntimeSettings(
                _env_file=None,
                database_url=owner_sqlalchemy,
                checkpoint_database_url=owner_psycopg,
                artifact_root=artifact_root,
                llm_provider="offline",
            )
        )

        environment = {**os.environ}
        environment.update(
            PGUSER=base.username or "",
            PGPASSWORD=base.password or "",
            PGDATABASE=database,
            FABGUARD_RUNTIME_DB_USER=names["api"],
            FABGUARD_RUNTIME_DB_PASSWORD=passwords["api"],
            FABGUARD_WORKER_DB_USER=names["worker"],
            FABGUARD_WORKER_DB_PASSWORD=passwords["worker"],
            FABGUARD_UI_DB_USER=names["ui"],
            FABGUARD_UI_DB_PASSWORD=passwords["ui"],
        )
        # Over a socket inside the container, PGHOST and PGPORT stay out of `docker exec -e`.
        if base.host:
            environment["PGHOST"] = base.host
        if base.port:
            environment["PGPORT"] = str(base.port)
        applied = subprocess.run(
            [*psql, "-X", "-q", "-v", "ON_ERROR_STOP=1"],
            input=ROLE_SQL.read_text(encoding="utf-8"),
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert applied.returncode == 0, f"runtime_role.sql failed: {applied.stderr}"
        # Applying it again is the documented way to refresh passwords and repair drift.
        again = subprocess.run(
            [*psql, "-X", "-q", "-v", "ON_ERROR_STOP=1"],
            input=ROLE_SQL.read_text(encoding="utf-8"),
            env=environment,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert again.returncode == 0, f"second run of runtime_role.sql failed: {again.stderr}"

        yield SimpleNamespace(
            names=names,
            api=url(names["api"], passwords["api"], "postgresql+psycopg"),
            worker=url(names["worker"], passwords["worker"], "postgresql+psycopg"),
            worker_checkpoints=url(names["worker"], passwords["worker"], "postgresql"),
            ui=url(names["ui"], passwords["ui"], "postgresql+psycopg"),
            dsn={kind: url(names[kind], passwords[kind], "postgresql") for kind in names},
            owner_dsn=owner_psycopg,
        )
    finally:
        with psycopg.connect(owner_url, autocommit=True) as connection:
            if created_database:
                connection.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                        sql.Identifier(database)
                    )
                )
            for name in names.values():
                connection.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(name)))


def _tokens() -> dict[str, Principal]:
    return {
        PRODUCER_TOKEN: Principal("producer", frozenset({"producer"})),
        ANALYST_TOKEN: Principal("analyst", frozenset({"analyst"})),
        REVIEWER_TOKEN: Principal("reviewer", frozenset({"reviewer"})),
    }


def test_no_role_is_a_superuser_and_the_three_differ_from_the_owner(roles):
    with psycopg.connect(roles.owner_dsn) as connection:
        rows = connection.execute(
            "SELECT rolname, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls "
            "FROM pg_roles WHERE rolname = ANY(%s)",
            (list(roles.names.values()),),
        ).fetchall()
    assert len(rows) == 3
    assert all(not any(flags) for _, *flags in rows)


def test_the_api_the_worker_and_the_ui_run_an_incident_to_an_approved_ticket(
    roles, replay_fixture, tmp_path, serve_app
):
    artifact_root = tmp_path / "artifacts"
    api_db = Database(roles.api, artifact_root=artifact_root)
    worker_db = Database(roles.worker, artifact_root=artifact_root)
    ui_db = Database(roles.ui, artifact_root=artifact_root)
    try:
        app = create_app(api_db, api_keys=_tokens())
        with serve_app(app) as api_url:
            analyst = {"Authorization": f"Bearer {ANALYST_TOKEN}"}
            reviewer = {"Authorization": f"Bearer {REVIEWER_TOKEN}"}

            # The ui role registers the evidence artifact; the api role ingests the event.
            submitted = register_and_submit(
                replay_fixture,
                database_url=roles.ui,
                api_url=api_url,
                api_token=PRODUCER_TOKEN,
                artifact_root=artifact_root,
            )
            assert submitted["created"]
            incident_id = submitted["incident"]["id"]
            repeated = register_and_submit(
                replay_fixture,
                database_url=roles.ui,
                api_url=api_url,
                api_token=PRODUCER_TOKEN,
                artifact_root=artifact_root,
            )
            assert not repeated["created"] and repeated["incident"]["id"] == incident_id

            listing = httpx.get(f"{api_url}/v1/incidents?limit=5", headers=analyst)
            assert listing.status_code == 200
            assert incident_id in {row["id"] for row in listing.json()["incidents"]}
            assert httpx.get(f"{api_url}/v1/incidents/{incident_id}", headers=analyst).is_success
            assert httpx.get(f"{api_url}/readyz").status_code == 200
            assert "fabguard_http_requests_total" in httpx.get(f"{api_url}/metrics").text

            # The worker role claims the delivery, investigates, saves the report and checkpoints.
            llm = LocalTemplateLLM()
            with pooled_postgres_saver(roles.worker_checkpoints) as saver:
                graph = build_langgraph(
                    InvestigationGraph(
                        postgres_retriever(roles.worker, embedder="hash", mode="fts"),
                        llm,
                        adaptive=False,
                    ),
                    checkpointer=saver,
                )
                metrics = WorkerMetrics(worker_db)
                worker = InvestigationWorker(
                    worker_db, RuntimeGraphRunner(worker_db, graph), metrics=metrics
                )
                assert worker.run_once().outcome == "completed"
                assert worker.run_once().outcome == "idle"

                from prometheus_client import generate_latest

                assert b"fabguard_" in generate_latest(metrics.registry)

                endpoint = f"{api_url}/v1/incidents/{incident_id}"
                report = httpx.get(endpoint, headers=reviewer).json()["reports"][0]
                assert report["status"] == "ready" and report["content"]["verification"]["passed"]

                # The api role is the only writer of approvals and tickets.
                body = {"report_revision": 1, "action": "create_internal_ticket"}
                approved = httpx.post(
                    f"{endpoint}/approve",
                    headers={**reviewer, "Idempotency-Key": "approval:roles-fixture"},
                    json=body,
                )
                assert approved.status_code == 200 and approved.json()["created"]
                second = httpx.post(
                    f"{endpoint}/approve",
                    headers={**reviewer, "Idempotency-Key": "approval:roles-second"},
                    json=body,
                )
                assert second.status_code == 200 and not second.json()["created"]

                # A re-investigation request is an api write; the worker then runs revision 2.
                requested = httpx.post(
                    f"{endpoint}/investigations",
                    headers={**analyst, "Idempotency-Key": "revision:roles-fixture"},
                )
                assert requested.status_code == 202
                assert worker.run_once().outcome == "completed"
                refreshed = httpx.get(endpoint, headers=reviewer).json()
                assert [item["revision"] for item in refreshed["reports"]] == [1, 2]
                assert len(refreshed["tickets"]) == 1

            # The worker's other delivery writes: release, infrastructure release, dead-letter.
            assert (
                httpx.post(
                    f"{endpoint}/investigations",
                    headers={**analyst, "Idempotency-Key": "revision:roles-third"},
                ).status_code
                == 202
            )
            claimed = worker_db.claim_event("roles-test-worker", lease_seconds=60, max_attempts=3)
            assert claimed is not None
            worker_db.release_event(claimed.id, "roles-test-worker", "released by the test")
            claimed = worker_db.claim_event("roles-test-worker", lease_seconds=60, max_attempts=3)
            assert claimed is not None
            assert (
                worker_db.release_event_for_infrastructure(
                    claimed.id, "roles-test-worker", "provider down", max_releases=2
                )
                == "released"
            )
            claimed = worker_db.claim_event("roles-test-worker", lease_seconds=60, max_attempts=1)
            assert claimed is not None
            assert (
                worker_db.fail_event(claimed.id, "roles-test-worker", "gave up", max_attempts=1)
                == "dead"
            )
            assert worker_db.get_incident(incident_id)["state"] == "failed"

        # The ui role reads incidents and the artifact it registered.
        assert ui_db.get_incident(incident_id)["id"] == incident_id
        assert incident_id in {row["id"] for row in ui_db.list_incidents()}
        evidence = ui_db.get_incident(incident_id)["evidence_artifact_id"]
        assert ui_db.resolve_artifact(evidence, incident_id=incident_id).is_file()
    finally:
        for database in (api_db, worker_db, ui_db):
            database.engine.dispose()


@pytest.mark.parametrize(
    ("role", "statement", "table"),
    [
        ("worker", "INSERT INTO approvals DEFAULT VALUES", "approvals"),
        ("worker", "INSERT INTO tickets DEFAULT VALUES", "tickets"),
        ("worker", "UPDATE approvals SET reviewer_id = 'someone-else'", "approvals"),
        ("ui", "INSERT INTO incidents DEFAULT VALUES", "incidents"),
        ("ui", "UPDATE incidents SET state = 'review'", "incidents"),
        ("ui", "INSERT INTO reports DEFAULT VALUES", "reports"),
        ("ui", "INSERT INTO approvals DEFAULT VALUES", "approvals"),
        ("api", "DELETE FROM incidents", "incidents"),
        ("api", "DELETE FROM approvals", "approvals"),
        ("api", "UPDATE tickets SET payload = '{}'", "tickets"),
        ("api", "INSERT INTO reports DEFAULT VALUES", "reports"),
        ("api", "INSERT INTO artifact_references DEFAULT VALUES", "artifact_references"),
        ("worker", "DELETE FROM reports", "reports"),
        ("worker", "TRUNCATE incidents CASCADE", "incidents"),
    ],
)
def test_a_role_cannot_write_what_it_was_not_granted(roles, role, statement, table):
    with (
        psycopg.connect(roles.dsn[role], autocommit=True) as connection,
        pytest.raises(psycopg.errors.InsufficientPrivilege, match=table),
    ):
        connection.execute(statement)


@pytest.mark.parametrize("role", ["api", "worker", "ui"])
def test_no_role_can_change_the_schema(roles, role):
    with psycopg.connect(roles.dsn[role], autocommit=True) as connection:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("CREATE TABLE role_probe (id integer)")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("ALTER TABLE incidents ADD COLUMN role_probe integer")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            connection.execute("DROP TABLE tickets")

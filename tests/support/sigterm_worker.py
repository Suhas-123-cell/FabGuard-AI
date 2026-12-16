"""Subprocess fixture: a worker whose runner is mid-investigation when SIGTERM lands."""

import hashlib
import sys
import time
from pathlib import Path

from fabguard.storage import Database
from fabguard.worker import InvestigationWorker, ShutdownSignal, install_signal_handlers, run_loop

url, artifact_root, started = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
database = Database(url, artifact_root=artifact_root)
artifact_root.mkdir(parents=True, exist_ok=True)
database.create_schema_for_tests()
evidence = artifact_root / "evidence"
evidence.write_bytes(b"x")
artifact_id = database.register_artifact(
    artifact_key="sigterm:evidence", path=evidence, sha256=hashlib.sha256(b"x").hexdigest()
)
database.ingest_event(
    delivery_key="sigterm:event01",
    evidence_artifact_id=artifact_id,
    prediction={"score": 1},
    evidence_version="e1",
    model_version="m1",
    graph_version="g1",
    prompt_version="p1",
)
shutdown = ShutdownSignal(grace_seconds=0)


def runner(incident, investigation, *, ensure_owned):
    started.write_text("running")
    # Stand-in for graph nodes: ownership is checked between steps, as the real graph does.
    for _ in range(600):
        time.sleep(0.05)
        ensure_owned()
    raise AssertionError("SIGTERM never interrupted the investigation")


worker = InvestigationWorker(database, runner, worker_id="sigterm-worker", shutdown=shutdown)
restore = install_signal_handlers(shutdown)
try:
    raise SystemExit(
        run_loop(
            worker,
            shutdown,
            poll_seconds=0.1,
            once=False,
            emit=lambda r: print(
                __import__("json").dumps(__import__("dataclasses").asdict(r)), flush=True
            ),
        )
    )
finally:
    restore()

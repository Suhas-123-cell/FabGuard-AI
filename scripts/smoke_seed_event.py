"""Build and register one synthetic evidence artifact for scripts/smoke_test.sh.

Run it inside the ui container (the api mounts runs/ read-only) so it sees the same database and
artifact root as the API:

    docker compose exec -T ui python - < scripts/smoke_seed_event.py

It writes a small synthetic paired recording, runs it through the real ``replay_recording``
pipeline with a throwaway detector, registers the resulting artifact in the runtime database, and
prints the JSON body of the matching POST /v1/events request on stdout. Nothing here is real
bearing data and no model trained on real data is involved; the point is to exercise the
deployed ingest, worker, report and approval path.
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from pathlib import Path

import numpy as np
from joblib import dump

from fabguard.config import RuntimeSettings
from fabguard.replay import replay_recording
from fabguard.storage import Database
from fabguard.train import HealthyReferenceDetector

RECORDING_ID = "smoke-recording"
SAMPLE_RATE_HZ = 100
GRAPH_VERSION = "fabguard-graph-v1"
PROMPT_VERSION = "fabguard-report-v1"


def _write_inputs(directory: Path) -> tuple[Path, Path]:
    seconds = np.arange(1000) / SAMPLE_RATE_HZ
    matrix = np.column_stack(
        [
            3 * np.sin(2 * np.pi * 8 * seconds),
            np.sin(2 * np.pi * 6 * seconds),
            np.full(1000, 1750),
            np.full(1000, 400),
            np.full(1000, 25),
        ]
    )
    source = directory / "recording.csv"
    np.savetxt(source, matrix, delimiter=",")
    manifest = directory / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "recording_id": RECORDING_ID,
                        "canonical_path": str(source),
                        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                        "technically_usable": True,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    model = directory / "model.joblib"
    dump(
        {
            "bundle_version": 1,
            "evaluation_scope": "synthetic smoke fixture; no evaluation",
            "model_version": "smoke-model-v1",
            "model_family": "healthy_reference",
            "feature_policy": "fusion",
            "feature_columns": ["vibration__rms"],
            "threshold": 2.0,
            "sample_rate_hz": SAMPLE_RATE_HZ,
            "window_seconds": 1.0,
            "hop_seconds": 0.5,
            "frequency_bands_hz": ((0.0, 50.0),),
            "estimator": HealthyReferenceDetector().fit(np.array([[0.6], [0.7], [0.8]])),
        },
        model,
    )
    model.with_suffix(".joblib.sha256").write_text(
        hashlib.sha256(model.read_bytes()).hexdigest(), encoding="ascii"
    )
    return manifest, model


def main() -> None:
    settings = RuntimeSettings()
    artifact_root = Path(settings.artifact_root)
    with tempfile.TemporaryDirectory() as scratch:
        manifest, model = _write_inputs(Path(scratch))
        result = replay_recording(
            manifest_path=manifest,
            model_path=model,
            recording_id=RECORDING_ID,
            output_directory=artifact_root / "smoke",
        )
    path = Path(result["artifact_path"])
    database = Database(settings.require_database_url(), artifact_root=artifact_root)
    try:
        artifact_id = database.register_artifact(
            artifact_key=f"smoke:{result['artifact_id']}",
            path=path,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        )
    finally:
        database.engine.dispose()
    prediction = result["prediction"]
    event = {
        "evidence_artifact_id": artifact_id,
        "prediction": {
            "score": prediction["score"],
            "threshold": prediction["threshold"],
            "decision": prediction["decision"],
            "evaluation_scope": result["evaluation_scope"],
        },
        "evidence_version": result["preprocessing_version"],
        "model_version": result["model_version"],
        "graph_version": GRAPH_VERSION,
        "prompt_version": PROMPT_VERSION,
    }
    json.dump({"artifact_key": result["artifact_id"], "event": event}, sys.stdout)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()

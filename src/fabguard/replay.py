"""Replay one opaque UORED recording through the frozen local detector."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from joblib import load

from fabguard.alerting import DEFAULT_ALERT_RULE, persistent_score
from fabguard.calibration import calibrated_threshold
from fabguard.config import (
    ConfigurationError,
    exit_on_configuration_error,
    load_runtime_settings,
)
from fabguard.data import CHANNEL_MAPPING, read_numeric_table
from fabguard.signals import assess_quality, extract_recording_features
from fabguard.storage import Database, file_sha256
from fabguard.train import anomaly_scores


def _manifest_entry(manifest_path: str | Path, recording_id: str) -> dict[str, Any]:
    payload = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    entries = payload.get("entries", payload)
    matches = [entry for entry in entries if entry.get("recording_id") == recording_id]
    if len(matches) != 1:
        raise ValueError("recording_id was not found exactly once in the manifest")
    return matches[0]


def _artifact_id(recording_id: str, model_version: str, source_hash: str) -> str:
    digest = hashlib.sha256(f"{recording_id}:{model_version}:{source_hash}".encode()).hexdigest()
    return f"art_{digest[:32]}"


def replay_recording(
    *,
    manifest_path: str | Path,
    model_path: str | Path,
    recording_id: str,
    output_directory: str | Path = "runs/replays",
    baseline_scores: Sequence[float] | None = None,
    expected_model_sha256: str | None = None,
) -> dict[str, Any]:
    """Score all complete windows without exposing evaluator labels or source names.

    ``baseline_scores`` are this machine's healthy window scores; they can only raise the fleet
    threshold and raise ``InsufficientBaseline`` when too short to trust.

    ``model.joblib`` is a pickle, so loading it runs code. The ``.sha256`` sidecar next to it
    catches corruption but is no trust anchor: whoever can write the model's directory can write
    both. ``expected_model_sha256`` (``FABGUARD_MODEL_SHA256``) is the anchor: a digest that comes
    from configuration the writer cannot reach. When given, the sidecar is not consulted.
    """

    entry = _manifest_entry(manifest_path, recording_id)
    if not entry.get("technically_usable", False):
        raise ValueError("recording is not technically usable under the frozen audit")
    if file_sha256(entry["canonical_path"]) != entry["sha256"]:
        raise ValueError("recording failed integrity verification against the audit manifest")
    model_file = Path(model_path)
    if not model_file.is_file():
        raise ValueError(
            f"model file {model_file} not found; run fabguard-train or place model.joblib "
            "and model.joblib.sha256 under runs/"
        )
    if expected_model_sha256 is not None:
        expected_digest = expected_model_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", expected_digest):
            raise ValueError("the pinned model digest must be 64 hexadecimal characters")
        mismatch = "model artifact does not match the pinned FABGUARD_MODEL_SHA256"
    else:
        digest_file = model_file.with_suffix(model_file.suffix + ".sha256")
        if not digest_file.is_file():
            raise ValueError("model digest sidecar is missing")
        expected_digest = digest_file.read_text(encoding="ascii").strip()
        mismatch = "model artifact failed integrity verification"
    # Hash the bytes that are then loaded, so the file cannot change between check and use.
    model_bytes = model_file.read_bytes()
    if hashlib.sha256(model_bytes).hexdigest() != expected_digest:
        raise ValueError(mismatch)
    bundle = load(io.BytesIO(model_bytes))
    if bundle.get("bundle_version") != 1:
        raise ValueError("unsupported model bundle version")
    matrix = read_numeric_table(entry["canonical_path"])
    vibration = matrix[:, CHANNEL_MAPPING["vibration"]]
    audio = matrix[:, CHANNEL_MAPPING["audio"]]
    sample_rate = float(bundle["sample_rate_hz"])
    vibration_quality = assess_quality(vibration, sample_rate_hz=sample_rate)
    audio_quality = assess_quality(audio, sample_rate_hz=sample_rate)
    policy = str(bundle["feature_policy"])
    if not vibration_quality.is_usable:
        raise ValueError("vibration evidence failed the frozen technical quality gate")
    if policy in {"audio", "fusion"} and not audio_quality.is_usable:
        raise ValueError(f"the deployed {policy} policy requires usable paired audio")

    arguments = {
        "sample_rate_hz": sample_rate,
        "window_seconds": float(bundle["window_seconds"]),
        "hop_seconds": float(bundle["hop_seconds"]),
        "frequency_bands_hz": tuple(tuple(band) for band in bundle["frequency_bands_hz"]),
    }
    vibration_rows = extract_recording_features(vibration, **arguments)
    audio_rows = extract_recording_features(audio, **arguments)
    if len(vibration_rows) != len(audio_rows):
        raise RuntimeError("paired modalities produced different complete-window counts")
    model_rows: list[list[float]] = []
    windows: list[dict[str, Any]] = []
    for vibration_row, audio_row in zip(vibration_rows, audio_rows, strict=True):
        merged = {
            **{f"vibration__{key}": value for key, value in vibration_row.items()},
            **{f"audio__{key}": value for key, value in audio_row.items()},
        }
        model_rows.append([float(merged[column]) for column in bundle["feature_columns"]])
        windows.append(
            {
                "window_index": int(vibration_row["window_index"]),
                "start_sample": int(vibration_row["start_sample"]),
                "end_sample": int(vibration_row["end_sample"]),
                "vibration_features": {
                    key: float(value)
                    for key, value in vibration_row.items()
                    if key not in {"window_index", "start_sample", "end_sample"}
                },
                "audio_features": {
                    key: float(value)
                    for key, value in audio_row.items()
                    if key not in {"window_index", "start_sample", "end_sample"}
                },
            }
        )
    scores = anomaly_scores(
        bundle["estimator"], bundle["model_family"], np.asarray(model_rows, dtype=float)
    )
    threshold = float(bundle["threshold"])
    threshold_source = "fleet"
    if baseline_scores is not None:
        threshold = calibrated_threshold(baseline_scores, threshold)
        threshold_source = "machine_baseline"
    for window, score in zip(windows, scores, strict=True):
        window["anomaly_score"] = float(score)
        window["threshold"] = threshold
        window["abnormal"] = bool(score >= threshold)
    rule = DEFAULT_ALERT_RULE
    persistent, selected_index = persistent_score(scores, rule)
    selected = windows[selected_index]
    artifact_id = _artifact_id(recording_id, bundle["model_version"], entry["sha256"])
    visible = min(len(vibration), int(sample_rate * 2))
    stride = max(1, visible // 4_000)
    centered = vibration[:visible] - np.mean(vibration[:visible])
    spectrum = np.abs(np.fft.rfft(centered * np.hanning(visible)))
    frequencies = np.fft.rfftfreq(visible, 1 / sample_rate)
    spectrum_stride = max(1, len(frequencies) // 4_000)
    result = {
        "artifact_id": artifact_id,
        "recording_id": recording_id,
        "recorded_data_replay": True,
        "model_version": bundle["model_version"],
        "model_family": bundle["model_family"],
        "feature_policy": policy,
        "preprocessing_version": "fabguard-features-v1",
        # Bundles from fabguard-train carry no scope and keep the headline evaluation. A bundle
        # that is not that model (a test or smoke fixture) declares its own.
        "evaluation_scope": str(
            bundle.get("evaluation_scope")
            or "UORED v5 primary 15-bearing LOBO; window-level detector"
        ),
        "sample_rate_hz": sample_rate,
        "quality": {
            "vibration": vibration_quality.to_dict(),
            "audio": audio_quality.to_dict(),
        },
        "prediction": {
            "score": float(selected["anomaly_score"]),
            "threshold": threshold,
            "decision": "abnormal" if persistent >= threshold else "healthy",
            "alert_rule": rule.to_dict(),
            "threshold_source": threshold_source,
            "selected_window_index": selected_index,
        },
        "windows": windows,
        "preview": {
            "time_seconds": (np.arange(0, visible, stride) / sample_rate).tolist(),
            "vibration": vibration[:visible:stride].astype(float).tolist(),
            "frequency_hz": frequencies[::spectrum_stride].astype(float).tolist(),
            "spectrum_magnitude": spectrum[::spectrum_stride].astype(float).tolist(),
        },
    }
    destination = Path(output_directory)
    destination.mkdir(parents=True, exist_ok=True)
    artifact_path = destination / f"{artifact_id}.json"
    artifact_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    result["artifact_path"] = str(artifact_path.resolve())
    return result


def register_and_submit(
    result: dict[str, Any],
    *,
    database_url: str,
    api_url: str,
    api_token: str,
    artifact_root: str | Path | None = None,
    graph_version: str = "fabguard-graph-v1",
    prompt_version: str = "fabguard-report-v1",
) -> dict[str, Any]:
    """Register the opaque on-disk artifact, then send an idempotent API event."""

    path = Path(result["artifact_path"])
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    database = Database(database_url, artifact_root=artifact_root or path.parent)
    try:
        registered = database.register_artifact(
            artifact_key=f"replay:{result['artifact_id']}", path=path, sha256=digest
        )
    finally:
        database.engine.dispose()
    prediction = result["prediction"]
    response = httpx.post(
        f"{api_url.rstrip('/')}/v1/events",
        headers={
            "Authorization": f"Bearer {api_token}",
            "Idempotency-Key": f"replay:{result['artifact_id']}",
        },
        json={
            "evidence_artifact_id": registered,
            "prediction": {
                "score": prediction["score"],
                "threshold": prediction["threshold"],
                "decision": prediction["decision"],
                "evaluation_scope": result["evaluation_scope"],
            },
            "evidence_version": result["preprocessing_version"],
            "model_version": result["model_version"],
            "graph_version": graph_version,
            "prompt_version": prompt_version,
        },
        timeout=20,
    )
    response.raise_for_status()
    return response.json()


def main() -> None:
    settings = load_runtime_settings("fabguard-replay")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("recording_id")
    parser.add_argument("--manifest", default=settings.manifest)
    parser.add_argument("--model", default=settings.model)
    parser.add_argument("--output-dir", default=settings.artifact_root)
    parser.add_argument("--submit", action="store_true", help="submit using environment settings")
    args = parser.parse_args()
    result = replay_recording(
        manifest_path=args.manifest,
        model_path=args.model,
        recording_id=args.recording_id,
        output_directory=args.output_dir,
        expected_model_sha256=settings.model_sha256,
    )
    if args.submit:
        if not settings.producer_token:
            parser.error("FABGUARD_PRODUCER_TOKEN is required with --submit")
        try:
            database_url = settings.require_database_url()
        except ConfigurationError as exc:
            exit_on_configuration_error("fabguard-replay", exc)
        result["submission"] = register_and_submit(
            result,
            database_url=database_url,
            api_url=settings.api_url,
            api_token=settings.producer_token,
            artifact_root=settings.artifact_root,
            graph_version=settings.graph_version,
            prompt_version=settings.prompt_version,
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()

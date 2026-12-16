import hashlib
import json

import numpy as np
import pytest
from joblib import dump

from fabguard.replay import replay_recording
from fabguard.train import HealthyReferenceDetector


def test_replay_scores_opaque_recording_without_label_leakage(tmp_path):
    sample_rate = 100
    time = np.arange(200) / sample_rate
    matrix = np.column_stack(
        [
            np.sin(2 * np.pi * 8 * time),
            0.5 * np.sin(2 * np.pi * 6 * time),
            np.r_[1750, np.zeros(199)],
            np.r_[400, np.zeros(199)],
            np.full(200, 25.0),
        ]
    )
    source = tmp_path / "label-bearing-name.csv"
    np.savetxt(source, matrix, delimiter=",")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "recording_id": "opaque-recording-1",
                        "source_name": "secret-fault-label",
                        "health_state": "faulty",
                        "canonical_path": str(source),
                        "sha256": source_hash,
                        "technically_usable": True,
                    }
                ]
            }
        )
    )
    detector = HealthyReferenceDetector().fit(np.array([[0.6], [0.7], [0.8]]))
    bundle = tmp_path / "model.joblib"
    dump(
        {
            "bundle_version": 1,
            "model_version": "test-model",
            "model_family": "healthy_reference",
            "feature_policy": "vibration",
            "feature_columns": ["vibration__rms"],
            "threshold": 2.0,
            "sample_rate_hz": sample_rate,
            "window_seconds": 1.0,
            "hop_seconds": 0.5,
            "frequency_bands_hz": ((0.0, 50.0),),
            "estimator": detector,
        },
        bundle,
    )
    bundle.with_suffix(".joblib.sha256").write_text(hashlib.sha256(bundle.read_bytes()).hexdigest())

    result = replay_recording(
        manifest_path=manifest,
        model_path=bundle,
        recording_id="opaque-recording-1",
        output_directory=tmp_path / "artifacts",
    )

    assert len(result["windows"]) == 3
    assert result["recording_id"] == "opaque-recording-1"
    assert "source_name" not in result
    assert "health_state" not in result
    assert result["artifact_id"].startswith("art_")

    original = source.read_bytes()
    source.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="recording failed integrity"):
        replay_recording(
            manifest_path=manifest,
            model_path=bundle,
            recording_id="opaque-recording-1",
            output_directory=tmp_path / "changed-recording",
        )
    source.write_bytes(original)

    with bundle.open("ab") as sink:
        sink.write(b"tampered")
    with pytest.raises(ValueError, match="integrity verification"):
        replay_recording(
            manifest_path=manifest,
            model_path=bundle,
            recording_id="opaque-recording-1",
            output_directory=tmp_path / "tampered-artifacts",
        )


def test_missing_model_file_is_named_not_reported_as_a_missing_sidecar(tmp_path):
    source = tmp_path / "recording.csv"
    np.savetxt(source, np.zeros((200, 5)), delimiter=",")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "recording_id": "r1",
                        "canonical_path": str(source),
                        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                        "technically_usable": True,
                    }
                ]
            }
        )
    )
    missing = tmp_path / "runs" / "model.joblib"
    with pytest.raises(ValueError, match=r"model file .*model\.joblib not found.*fabguard-train"):
        replay_recording(manifest_path=manifest, model_path=missing, recording_id="r1")


def _replay_with_bundle_extras(tmp_path, **extras):
    sample_rate = 100
    source = tmp_path / "recording.csv"
    time = np.arange(200) / sample_rate
    matrix = np.column_stack(
        [np.sin(2 * np.pi * 8 * time), np.sin(2 * np.pi * 6 * time)]
        + [np.full(200, value) for value in (1750, 400, 25)]
    )
    np.savetxt(source, matrix, delimiter=",")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "recording_id": "r1",
                        "canonical_path": str(source),
                        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                        "technically_usable": True,
                    }
                ]
            }
        )
    )
    model = tmp_path / "model.joblib"
    dump(
        {
            "bundle_version": 1,
            "model_version": "scope-model",
            "model_family": "healthy_reference",
            "feature_policy": "fusion",
            "feature_columns": ["vibration__rms"],
            "threshold": 2.0,
            "sample_rate_hz": sample_rate,
            "window_seconds": 1.0,
            "hop_seconds": 0.5,
            "frequency_bands_hz": ((0.0, 50.0),),
            "estimator": HealthyReferenceDetector().fit(np.array([[0.6], [0.7], [0.8]])),
            **extras,
        },
        model,
    )
    model.with_suffix(".joblib.sha256").write_text(hashlib.sha256(model.read_bytes()).hexdigest())
    return replay_recording(
        manifest_path=manifest,
        model_path=model,
        recording_id="r1",
        output_directory=tmp_path / "artifacts",
    )


def test_a_bundle_can_declare_its_own_evaluation_scope(tmp_path):
    """A throwaway detector must not cite the headline UORED evaluation."""
    result = _replay_with_bundle_extras(
        tmp_path, evaluation_scope="synthetic smoke fixture; no evaluation"
    )
    assert result["evaluation_scope"] == "synthetic smoke fixture; no evaluation"


def test_a_bundle_without_a_scope_keeps_the_trained_model_evaluation_scope(tmp_path):
    result = _replay_with_bundle_extras(tmp_path)
    assert result["evaluation_scope"] == "UORED v5 primary 15-bearing LOBO; window-level detector"


def _model_and_manifest(tmp_path):
    source = tmp_path / "recording.csv"
    time = np.arange(200) / 100
    matrix = np.column_stack(
        [np.sin(2 * np.pi * 8 * time), np.sin(2 * np.pi * 6 * time)]
        + [np.full(200, value) for value in (1750, 400, 25)]
    )
    np.savetxt(source, matrix, delimiter=",")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "recording_id": "r1",
                        "canonical_path": str(source),
                        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                        "technically_usable": True,
                    }
                ]
            }
        )
    )
    model = tmp_path / "model.joblib"
    dump(
        {
            "bundle_version": 1,
            "model_version": "pinned-model",
            "model_family": "healthy_reference",
            "feature_policy": "fusion",
            "feature_columns": ["vibration__rms"],
            "threshold": 2.0,
            "sample_rate_hz": 100,
            "window_seconds": 1.0,
            "hop_seconds": 0.5,
            "frequency_bands_hz": ((0.0, 50.0),),
            "estimator": HealthyReferenceDetector().fit(np.array([[0.6], [0.7], [0.8]])),
        },
        model,
    )
    return manifest, model


def test_a_pinned_digest_is_the_trust_anchor_not_the_sidecar(tmp_path):
    """The sidecar sits beside the model, so whoever can replace one can replace both."""
    manifest, model = _model_and_manifest(tmp_path)
    pinned = hashlib.sha256(model.read_bytes()).hexdigest()
    # No sidecar at all: the pin is enough.
    result = replay_recording(
        manifest_path=manifest,
        model_path=model,
        recording_id="r1",
        output_directory=tmp_path / "artifacts",
        expected_model_sha256=pinned,
    )
    assert result["model_version"] == "pinned-model"

    # An attacker replaces the model and rewrites the sidecar to match: the pin still refuses it.
    model.write_bytes(model.read_bytes() + b"swapped")
    model.with_suffix(".joblib.sha256").write_text(hashlib.sha256(model.read_bytes()).hexdigest())
    with pytest.raises(ValueError, match="pinned FABGUARD_MODEL_SHA256"):
        replay_recording(
            manifest_path=manifest,
            model_path=model,
            recording_id="r1",
            output_directory=tmp_path / "swapped",
            expected_model_sha256=pinned,
        )


def test_a_malformed_pin_is_refused_before_the_model_is_read(tmp_path):
    manifest, model = _model_and_manifest(tmp_path)
    with pytest.raises(ValueError, match="64 hexadecimal"):
        replay_recording(
            manifest_path=manifest,
            model_path=model,
            recording_id="r1",
            output_directory=tmp_path / "artifacts",
            expected_model_sha256="not-a-digest",
        )


def test_the_verified_bytes_are_the_bytes_that_are_loaded(tmp_path, monkeypatch):
    """Hashing the path and then loading the path lets a writer swap the file in between."""
    from fabguard import replay

    manifest, model = _model_and_manifest(tmp_path)
    model.with_suffix(".joblib.sha256").write_text(hashlib.sha256(model.read_bytes()).hexdigest())
    seen = []
    real_load = replay.load

    def spy(source):
        seen.append(source)
        return real_load(source)

    monkeypatch.setattr(replay, "load", spy)
    replay_recording(
        manifest_path=manifest,
        model_path=model,
        recording_id="r1",
        output_directory=tmp_path / "artifacts",
    )
    assert seen and not isinstance(seen[0], (str, bytes)) and not hasattr(seen[0], "__fspath__")

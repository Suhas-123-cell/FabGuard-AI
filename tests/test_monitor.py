import contextlib
import io
import json
import os
import signal as signals
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest
import soundfile

from fabguard.calibration import InsufficientBaseline
from fabguard.monitor import SAMPLE_RATE_HZ, Monitor, read_pcm, read_wav, run


def _machine(seconds: float, *, fault_after: float | None = None, rate: int = SAMPLE_RATE_HZ):
    """A hum plus noise; after ``fault_after`` seconds, periodic impacts like a damaged bearing."""
    rng = np.random.default_rng(5)
    t = np.arange(int(seconds * rate)) / rate
    signal = 0.2 * np.sin(2 * np.pi * 120 * t) + rng.normal(0, 0.02, t.size)
    if fault_after is not None:
        impacts = (t >= fault_after) & (np.mod(t, 1 / 37) < 0.0004)
        signal[impacts] += 0.6
    return signal


def _events(signal, tmp_path, baseline_seconds=61.0, **kwargs):
    monitor = Monitor(baseline_seconds=baseline_seconds, modality="vibration", source="fan-1")
    chunks = (signal[i : i + 9_999] for i in range(0, signal.size, 9_999))  # odd chunk size
    return list(run(chunks, monitor, output_directory=tmp_path, **kwargs))


def _submission(events):
    """The one outcome line of the one alarm these recordings raise."""
    (outcome,) = [e for e in events if e["event"] == "submission"]
    return outcome


def test_commissions_then_stays_quiet_on_the_same_machine(tmp_path):
    events = _events(_machine(100), tmp_path)
    assert events[0]["event"] == "commissioned" and events[0]["baseline_windows"] == 121
    windows = [e for e in events if e["event"] in {"window", "alarm"}]
    assert len(windows) == (100 - 1) * 2 + 1 - 121
    assert not any(e["alarm"] for e in windows)
    assert not list(tmp_path.iterdir())


def test_fault_raises_one_alarm_with_replay_shaped_evidence(tmp_path):
    submitted = []
    events = _events(_machine(100, fault_after=80), tmp_path, submit=submitted.append)
    outcome = _submission(events)
    events.remove(outcome)  # the rest are windows
    alarms = [e for e in events if e["event"] == "alarm"]
    assert len(alarms) == 1 and 80 <= alarms[0]["t_seconds"] <= 82
    assert all(e["alarm"] for e in events if e["t_seconds"] > alarms[0]["t_seconds"])
    artifact = json.loads(Path(alarms[0]["artifact_path"]).read_text())
    assert submitted[0]["artifact_id"] == artifact["artifact_id"]
    selected = artifact["windows"][artifact["prediction"]["selected_window_index"]]
    assert selected["anomaly_score"] == artifact["prediction"]["score"] >= selected["threshold"]
    assert artifact["windows"][0]["start_sample"] == 0 and len(artifact["windows"]) == 20
    assert set(selected["vibration_features"]) and selected["audio_features"] == {}
    assert artifact["quality"]["vibration"]["is_usable"]
    assert artifact["quality"]["audio"] == {"is_usable": False, "issues": ["not_recorded"]}


def test_alarm_evidence_runs_through_the_investigation_worker(tmp_path):
    from langgraph.checkpoint.memory import InMemorySaver

    from fabguard.graph import InvestigationGraph, build_langgraph
    from fabguard.llm import LocalTemplateLLM
    from fabguard.retrieval import InMemoryRetriever, Passage
    from fabguard.storage import Database, file_sha256
    from fabguard.worker import InvestigationWorker, RuntimeGraphRunner

    root = tmp_path / "artifacts"
    alarm = next(e for e in _events(_machine(100, fault_after=80), root) if e["event"] == "alarm")
    artifact = json.loads(Path(alarm["artifact_path"]).read_text())
    db = Database(f"sqlite:///{tmp_path / 'runtime.db'}", artifact_root=root)
    db.create_schema_for_tests()
    registered = db.register_artifact(
        artifact_key=f"monitor:{artifact['artifact_id']}",
        path=alarm["artifact_path"],
        sha256=file_sha256(alarm["artifact_path"]),
    )
    prediction = artifact["prediction"]
    incident, _ = db.ingest_event(
        delivery_key=f"monitor:{artifact['artifact_id']}",
        evidence_artifact_id=registered,
        prediction={
            **{key: prediction[key] for key in ("score", "threshold", "decision")},
            "evaluation_scope": artifact["evaluation_scope"],
        },
        evidence_version=artifact["preprocessing_version"],
        model_version=artifact["model_version"],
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
    graph = build_langgraph(
        InvestigationGraph(InMemoryRetriever([passage]), LocalTemplateLLM(), adaptive=False),
        checkpointer=InMemorySaver(),
    )
    result = InvestigationWorker(db, RuntimeGraphRunner(db, graph), worker_id="w").run_once()
    assert result.outcome == "completed"
    assert db.get_incident(incident["id"])["reports"][0]["status"] == "ready"


def test_short_baseline_is_refused():
    with pytest.raises(InsufficientBaseline):
        Monitor(baseline_seconds=30, modality="audio", source="fan-1")


def test_wav_and_pcm_inputs_are_resampled_to_42_khz(tmp_path):
    signal = _machine(2, rate=48_000)
    path = tmp_path / "fan.wav"
    soundfile.write(path, np.column_stack([signal, signal]), 48_000)
    assert sum(len(chunk) for chunk in read_wav(path, channel=1)) == 2 * SAMPLE_RATE_HZ
    pcm = (signal * 32767).astype("<i2").tobytes()
    chunks = list(read_pcm(io.BytesIO(pcm[:-1]), 48_000))  # a torn final sample is dropped
    assert abs(sum(len(chunk) for chunk in chunks) - 2 * SAMPLE_RATE_HZ) <= len(chunks)
    with pytest.raises(ValueError, match="channel"):
        next(read_wav(path, channel=2))


def test_failed_submission_is_recorded_and_the_stream_keeps_flowing(tmp_path):
    """An API restart used to kill the monitor at the moment an alarm fired."""
    import httpx

    attempts = []

    def unreachable(artifact):
        attempts.append(artifact["artifact_id"])
        raise httpx.ConnectError("connection refused")

    events = _events(
        _machine(100, fault_after=80),
        tmp_path,
        submit=unreachable,
        submit_attempts=3,
        sleep=lambda _: None,
    )
    alarm = next(e for e in events if e["event"] == "alarm")
    outcome = _submission(events)
    assert len(attempts) == 3 and len(set(attempts)) == 1  # same artifact, retried
    assert alarm["submission"] == "queued" and "ConnectError" in outcome["result"]["error"]
    assert outcome["artifact_path"] == alarm["artifact_path"]
    assert Path(alarm["artifact_path"]).is_file()  # evidence is still on disk
    windows = [e for e in events if e["event"] != "submission"]
    assert windows[-1]["t_seconds"] > alarm["t_seconds"]  # and the stream was fully consumed


def test_a_slow_submission_does_not_pause_the_stream(tmp_path):
    """Inline submission used to block the audio reader for the whole retry budget."""
    api_is_back = threading.Event()

    def slow(artifact):
        assert api_is_back.wait(30), "the stream waited on the submission"
        return {"created": True}

    monitor = Monitor(baseline_seconds=61.0, modality="vibration", source="fan-1")
    signal = _machine(100, fault_after=80)
    chunks = (signal[i : i + 9_999] for i in range(0, signal.size, 9_999))
    stream = run(chunks, monitor, output_directory=tmp_path, submit=slow)
    events = []
    for event in stream:
        events.append(event)
        if not api_is_back.is_set() and event["t_seconds"] >= 98:
            # Windows long after the alarm were read while its submission was still stuck.
            assert not any(e["event"] == "submission" for e in events)
            api_is_back.set()
    alarm = next(e for e in events if e["event"] == "alarm")
    assert alarm["submission"] == "queued"
    assert _submission(events)["result"] == {"created": True}


def test_transient_submission_failure_is_retried_to_success(tmp_path):
    import httpx

    calls = []

    def flaky(artifact):
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError("connection refused")
        return {"created": True}

    events = _events(_machine(100, fault_after=80), tmp_path, submit=flaky, sleep=lambda _: None)
    assert _submission(events)["result"] == {"created": True} and len(calls) == 3


def test_client_error_is_not_retried(tmp_path):
    import httpx

    calls = []

    def rejected(artifact):
        calls.append(1)
        request = httpx.Request("POST", "http://api/v1/events")
        raise httpx.HTTPStatusError(
            "422", request=request, response=httpx.Response(422, request=request)
        )

    events = _events(_machine(100, fault_after=80), tmp_path, submit=rejected, sleep=lambda _: None)
    assert len(calls) == 1 and "422" in _submission(events)["result"]["error"]


@pytest.mark.parametrize(
    "error",
    [ValueError("artifact is outside FABGUARD_ARTIFACT_ROOT"), RuntimeError("unexpected")],
)
def test_an_unexpected_submission_error_is_reported_not_lost(tmp_path, error):
    """An error outside the retried kinds used to kill the submitter thread without a word.

    The alarm stayed "queued" for good, no outcome line was written, and every later alarm
    queued behind a thread that no longer existed.
    """
    calls = []

    def broken(artifact):
        calls.append(1)
        raise error

    events = _events(_machine(100, fault_after=80), tmp_path, submit=broken, sleep=lambda _: None)
    outcome = _submission(events)
    assert len(calls) == 1  # not an outage, so not retried
    assert outcome["result"]["error"] == f"{type(error).__name__}: {error}"
    assert Path(outcome["artifact_path"]).is_file()


def test_an_interrupted_stream_names_the_alarms_it_did_not_submit(tmp_path, caplog):
    """Ctrl-C used to drop queued submissions with the daemon thread and say nothing."""
    release = threading.Event()

    def stuck(artifact):
        release.wait(30)
        return {"created": True}

    monitor = Monitor(baseline_seconds=61.0, modality="vibration", source="fan-1")
    signal = _machine(100, fault_after=80)
    chunks = (signal[i : i + 9_999] for i in range(0, signal.size, 9_999))
    stream = run(chunks, monitor, output_directory=tmp_path, submit=stuck)
    alarm = next(e for e in stream if e["event"] == "alarm")
    with caplog.at_level("WARNING", logger="fabguard.monitor"):
        stream.close()  # what an interrupted caller does to the generator
    release.set()
    unsent = [r for r in caplog.records if "not submitted" in r.getMessage()]
    assert len(unsent) == 1 and alarm["artifact_path"] in unsent[0].getMessage()


def test_a_finished_stream_reports_no_unsubmitted_alarms(tmp_path, caplog):
    with caplog.at_level("WARNING", logger="fabguard.monitor"):
        events = _events(
            _machine(100, fault_after=80), tmp_path, submit=lambda a: {"created": True}
        )
    assert _submission(events)["result"] == {"created": True}
    assert not [r for r in caplog.records if "not submitted" in r.getMessage()]


def test_sigterm_names_the_alarms_not_submitted_as_ctrl_c_does(tmp_path):
    """docker stop, a service stop and timeout send SIGTERM, which dropped queued alarms mutely."""
    pcm = (_machine(100, fault_after=80) * 32767).astype("<i2").tobytes()
    env = {
        **os.environ,
        "FABGUARD_PRODUCER_TOKEN": "producer-fixture-012345",
        # Nothing listens here, so the one alarm stays in retry while the signal arrives.
        "FABGUARD_DATABASE_URL": "postgresql+psycopg://u:p@127.0.0.1:1/fabguard",
        "FABGUARD_API_URL": "http://127.0.0.1:1",
        "FABGUARD_ARTIFACT_ROOT": str(tmp_path),
    }
    command = [sys.executable, "-m", "fabguard.monitor", "-", "--baseline-seconds", "61"]
    command += ["--modality", "vibration", "--submit", "--output-dir", str(tmp_path)]
    out, err = tmp_path / "out.jsonl", tmp_path / "err.log"
    with out.open("wb") as stdout, err.open("wb") as stderr:
        process = subprocess.Popen(
            command, env=env, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr
        )

    def feed() -> None:
        with contextlib.suppress(OSError):
            process.stdin.write(pcm)
            process.stdin.flush()  # and left open: the stream has not ended

    writer = threading.Thread(target=feed, daemon=True)
    try:
        writer.start()
        deadline = time.monotonic() + 60
        while b'"event": "alarm"' not in out.read_bytes() and time.monotonic() < deadline:
            assert process.poll() is None, err.read_text()
            time.sleep(0.05)
        assert b'"event": "alarm"' in out.read_bytes()
        process.send_signal(signals.SIGTERM)
        process.wait(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
        writer.join(timeout=10)
        with contextlib.suppress(OSError):
            process.stdin.close()
    assert process.returncode == 0, err.read_text()
    assert "alarm not submitted before exit; submit" in err.read_text()


@pytest.mark.parametrize(
    ("seconds", "problem"),
    [
        ("20", "is too short: need 120"),
        ("nan", "must be a finite number"),
        ("inf", "must be a finite number"),
    ],
)
def test_an_unusable_baseline_is_a_usage_error(monkeypatch, capsys, tmp_path, seconds, problem):
    from fabguard import monitor

    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.setattr(sys, "argv", ["fabguard-monitor", "-", "--baseline-seconds", seconds])
    with pytest.raises(SystemExit) as stopped:
        monitor.main()
    assert stopped.value.code == 2
    last = capsys.readouterr().err.strip().splitlines()[-1]
    assert last.startswith(f"fabguard-monitor: error: --baseline-seconds {problem}")

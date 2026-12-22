"""Monitor one live or recorded channel against its own commissioning baseline.

Input is a WAV file or raw 16-bit little-endian mono PCM on stdin, so any sensor or microphone that
a capture tool can stream works (see the README). Audio is resampled to 42 kHz and cut into the
product's one-second windows at a half-second hop. The first ``--baseline-seconds`` are taken as
this machine's healthy state and fit a healthy reference; every later window prints one JSON line
with a causal 3-of-5 alarm. Nothing checks that the baseline really is healthy, and a baseline fit
on a machine that is already damaged will learn that damage as normal.

Each alarm onset writes an evidence artifact in the replay schema. ``--submit`` sends it to the API
for an investigation; the investigation reads vibration evidence, so submission needs
``--modality vibration``. Submission runs on a background thread and reports its outcome as a
separate ``submission`` line, so an API outage does not pause the stream.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import queue
import signal
import sys
import threading
import time
from collections import deque
from collections.abc import Generator, Iterable, Iterator
from math import gcd
from pathlib import Path
from typing import Any, BinaryIO

import httpx
import numpy as np
import soundfile
from scipy.signal import resample_poly
from sqlalchemy.exc import SQLAlchemyError

from fabguard.alerting import DEFAULT_ALERT_RULE
from fabguard.calibration import MIN_BASELINE_WINDOWS, InsufficientBaseline
from fabguard.config import (
    ConfigurationError,
    exit_on_configuration_error,
    load_runtime_settings,
)
from fabguard.signals import (
    DEFAULT_HOP_SECONDS,
    DEFAULT_SAMPLE_RATE_HZ,
    DEFAULT_WINDOW_SECONDS,
    FEATURE_COLUMNS,
    assess_quality,
    extract_features,
)
from fabguard.train import HealthyReferenceDetector

SAMPLE_RATE_HZ = int(DEFAULT_SAMPLE_RATE_HZ)
WINDOW = int(DEFAULT_WINDOW_SECONDS * SAMPLE_RATE_HZ)
HOP = int(DEFAULT_HOP_SECONDS * SAMPLE_RATE_HZ)
THRESHOLD_QUANTILE = 0.99
CONTEXT_WINDOWS = 20  # about ten seconds of evidence before an alarm
NOT_RECORDED = {"is_usable": False, "issues": ["not_recorded"]}


def baseline_windows(seconds: float) -> int:
    return int((seconds - DEFAULT_WINDOW_SECONDS) / DEFAULT_HOP_SECONDS) + 1


def resample(samples: np.ndarray, rate: int) -> np.ndarray:
    divisor = gcd(SAMPLE_RATE_HZ, rate)
    return resample_poly(samples, SAMPLE_RATE_HZ // divisor, rate // divisor)


def read_wav(
    path: str | Path, channel: int = 0, chunk_seconds: float = 1.0
) -> Iterator[np.ndarray]:
    """Yield chunks at 42 kHz, so a file is processed exactly as a live stream would be."""
    data, rate = soundfile.read(path, dtype="float64", always_2d=True)
    if not 0 <= channel < data.shape[1]:
        raise ValueError(f"channel {channel} not in a {data.shape[1]}-channel file")
    signal = data[:, channel] if rate == SAMPLE_RATE_HZ else resample(data[:, channel], rate)
    step = int(chunk_seconds * SAMPLE_RATE_HZ)
    for start in range(0, len(signal), step):
        yield signal[start : start + step]


def read_pcm(stream: BinaryIO, rate: int = SAMPLE_RATE_HZ) -> Iterator[np.ndarray]:
    """Yield chunks of raw s16le mono PCM, resampled per chunk when ``rate`` differs."""
    leftover = b""
    while chunk := stream.read(rate * 2 // 4):  # about a quarter second
        chunk, leftover = leftover + chunk, b""
        if len(chunk) % 2:
            chunk, leftover = chunk[:-1], chunk[-1:]
        samples = np.frombuffer(chunk, dtype="<i2").astype(np.float64) / 32768.0
        yield samples if rate == SAMPLE_RATE_HZ else resample(samples, rate)


class Monitor:
    """Commission on the first windows, then score each new window causally."""

    def __init__(self, *, baseline_seconds: float, modality: str, source: str) -> None:
        self.needed = baseline_windows(baseline_seconds)
        if self.needed < MIN_BASELINE_WINDOWS:
            raise InsufficientBaseline(
                f"need {MIN_BASELINE_WINDOWS} baseline windows, {baseline_seconds} s gives "
                f"{self.needed}"
            )
        self.modality, self.source = modality, source
        self.buffer = np.empty(0)
        self.consumed = 0  # samples dropped from the front of the buffer
        self.next_start = 0
        self.baseline: list[np.ndarray] = []
        self.model: HealthyReferenceDetector | None = None
        self.threshold = np.nan
        self.model_version = ""
        self.recent: deque[bool] = deque(maxlen=DEFAULT_ALERT_RULE.window_count)
        self.history: deque[dict[str, Any]] = deque(maxlen=CONTEXT_WINDOWS)
        self.samples: deque[np.ndarray] = deque(maxlen=CONTEXT_WINDOWS)
        self.alarm = False

    def feed(self, chunk: np.ndarray) -> Iterator[dict[str, Any]]:
        self.buffer = np.concatenate([self.buffer, chunk])
        while self.next_start + WINDOW <= self.consumed + len(self.buffer):
            offset = self.next_start - self.consumed
            window = self.buffer[offset : offset + WINDOW]
            start, self.next_start = self.next_start, self.next_start + HOP
            yield from self._window(start, window)
        drop = self.next_start - self.consumed
        self.buffer, self.consumed = self.buffer[drop:], self.next_start

    def _window(self, start: int, window: np.ndarray) -> Iterator[dict[str, Any]]:
        features = extract_features(window, sample_rate_hz=SAMPLE_RATE_HZ)
        vector = np.array([features[name] for name in FEATURE_COLUMNS])
        seconds = start / SAMPLE_RATE_HZ
        if not np.all(np.isfinite(vector)) or not assess_quality(window).is_usable:
            self.recent.append(False)
            yield {"event": "unusable", "t_seconds": seconds}
            return
        if self.model is None:
            self.baseline.append(vector)
            if len(self.baseline) == self.needed:
                yield self._commission(seconds)
            return
        score = float(self.model.score_samples(vector[None])[0])
        abnormal = score >= self.threshold
        self.recent.append(abnormal)
        alarm = sum(self.recent) >= DEFAULT_ALERT_RULE.min_abnormal
        self.history.append(
            {
                "start_sample": start,
                "end_sample": start + WINDOW,
                f"{self.modality}_features": features,
                "anomaly_score": score,
                "threshold": self.threshold,
                "abnormal": bool(abnormal),
            }
        )
        self.samples.append(window.copy())
        event = {
            "event": "window",
            "t_seconds": seconds,
            "score": round(score, 4),
            "threshold": round(self.threshold, 4),
            "abnormal": bool(abnormal),
            "alarm": bool(alarm),
        }
        if alarm and not self.alarm:
            event["event"] = "alarm"
            event["artifact"] = self.evidence()
        self.alarm = alarm
        yield event

    def _commission(self, seconds: float) -> dict[str, Any]:
        baseline = np.vstack(self.baseline)
        self.model = HealthyReferenceDetector().fit(baseline)
        fitted = self.model.score_samples(baseline)
        self.threshold = float(np.quantile(fitted, THRESHOLD_QUANTILE))
        digest = hashlib.sha256(baseline.tobytes()).hexdigest()
        self.model_version = f"commissioned-{digest[:16]}"
        return {
            "event": "commissioned",
            "t_seconds": seconds,
            "baseline_windows": len(self.baseline),
            "threshold": round(self.threshold, 4),
            "model_version": self.model_version,
        }

    def evidence(self) -> dict[str, Any]:
        """The last ``CONTEXT_WINDOWS`` windows, with the alarm window selected."""
        first = self.history[0]["start_sample"]
        other = "audio" if self.modality == "vibration" else "vibration"
        windows = [
            {
                **item,
                f"{other}_features": {},
                "window_index": index,
                "start_sample": item["start_sample"] - first,
                "end_sample": item["end_sample"] - first,
            }
            for index, item in enumerate(self.history)
        ]
        selected = windows[-1]
        # Windows overlap by half; one hop of each plus the whole last window is the raw span.
        samples = np.concatenate([w[:HOP] for w in list(self.samples)[:-1]] + [self.samples[-1]])
        digest = hashlib.sha256(f"{self.source}:{self.model_version}:{first}".encode()).hexdigest()
        quality = assess_quality(samples, sample_rate_hz=SAMPLE_RATE_HZ).to_dict()
        return {
            "artifact_id": f"art_{digest[:32]}",
            "recording_id": self.source,
            "recorded_data_replay": False,
            "stream_offset_seconds": first / SAMPLE_RATE_HZ,
            "model_version": self.model_version,
            "model_family": "healthy_reference",
            "feature_policy": self.modality,
            "preprocessing_version": "fabguard-features-v1",
            "evaluation_scope": "per-machine commissioning baseline; not validated on this machine",
            "sample_rate_hz": float(SAMPLE_RATE_HZ),
            "quality": {self.modality: quality, other: NOT_RECORDED},
            "prediction": {
                "score": selected["anomaly_score"],
                "threshold": selected["threshold"],
                "decision": "abnormal",
                "alert_rule": DEFAULT_ALERT_RULE.to_dict(),
                "threshold_source": "machine_baseline",
                "selected_window_index": len(windows) - 1,
            },
            "windows": windows,
        }


logger = logging.getLogger(__name__)


def _submit_with_retry(
    submit: Any, artifact: dict[str, Any], *, attempts: int, sleep: Any
) -> dict[str, Any]:
    """Submit an alarm, retrying outages; never raise. Runs on the submitter thread.

    The idempotency key is derived from the artifact id, so retrying is safe. Client errors
    (4xx) are not retried: repeating a rejected request cannot help. Nor is any other error,
    such as an artifact outside FABGUARD_ARTIFACT_ROOT: it is not an outage. A final failure is
    returned as ``{"error": ...}`` and the artifact stays on disk for a later manual submit.
    """
    for attempt in range(1, attempts + 1):
        try:
            return submit(artifact)
        except (httpx.HTTPError, SQLAlchemyError, OSError) as exc:
            client_error = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500
            logger.warning(
                "alarm submission failed",
                exc_info=True,
                extra={"artifact_id": artifact["artifact_id"], "attempt": attempt},
            )
            if client_error or attempt == attempts:
                return {"error": f"{type(exc).__name__}: {exc}"}
            sleep(min(30.0, 2.0**attempt))
        except Exception as exc:
            # Raised here, it would end the submitter thread: this alarm would stay "queued"
            # with no outcome line, and every later alarm would queue behind a dead thread.
            logger.error(
                "alarm submission failed",
                exc_info=True,
                extra={"artifact_id": artifact["artifact_id"], "attempt": attempt},
            )
            return {"error": f"{type(exc).__name__}: {exc}"}
    return {"error": "no submission attempt was made"}


class _Submitter:
    """Submit alarms on one background thread, so the stream reader never waits on the API.

    A retried submission can take over a minute while the API is down. Run inline, that would
    stop the loop reading the audio stream, the capture pipe would back up and windows would be
    lost. Alarms are rare, so the queue is small; an alarm that does not fit is reported as an
    error and its artifact stays on disk for a manual submit.
    """

    def __init__(self, submit: Any, *, attempts: int, sleep: Any, capacity: int = 8):
        self._submit, self._attempts, self._sleep = submit, attempts, sleep
        self._pending: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=capacity)
        self._finished: queue.Queue[dict[str, Any]] = queue.Queue()
        # Offered alarms whose outcome the caller has not been given yet, by artifact id.
        # Only the caller's thread reads or changes it.
        self._unreported: dict[str, str] = {}
        self._thread = threading.Thread(target=self._work, name="fabguard-submit", daemon=True)
        self._thread.start()

    def _work(self) -> None:
        while (artifact := self._pending.get()) is not None:
            result = _submit_with_retry(
                self._submit, artifact, attempts=self._attempts, sleep=self._sleep
            )
            self._finished.put(
                {
                    "event": "submission",
                    "artifact_id": artifact["artifact_id"],
                    "artifact_path": artifact["artifact_path"],
                    "result": result,
                }
            )

    def offer(self, artifact: dict[str, Any]) -> bool:
        """Queue an alarm without blocking; False when the queue is full."""
        try:
            self._pending.put_nowait(artifact)
        except queue.Full:
            return False
        self._unreported[artifact["artifact_id"]] = artifact["artifact_path"]
        return True

    def finished(self) -> Iterator[dict[str, Any]]:
        """Results that are ready now; never waits."""
        while True:
            try:
                outcome = self._finished.get_nowait()
            except queue.Empty:
                return
            self._unreported.pop(outcome["artifact_id"], None)
            yield outcome

    def close(self) -> Iterator[dict[str, Any]]:
        """Wait for the queued submissions (the stream has ended) and return their results."""
        self._pending.put(None)
        self._thread.join()
        yield from self.finished()

    def unreported(self) -> list[str]:
        """Artifact paths of alarms whose outcome was never given to the caller."""
        return list(self._unreported.values())


def run(
    chunks: Iterable[np.ndarray],
    monitor: Monitor,
    *,
    output_directory: str | Path,
    submit: Any = None,
    submit_attempts: int = 4,
    sleep: Any = time.sleep,
) -> Generator[dict[str, Any]]:
    """Yield one event per window, plus one ``submission`` event per submitted alarm.

    An alarm is written to disk and queued for submission (``"submission": "queued"``). The
    outcome arrives later as its own event, between chunks or when the stream ends. If the
    stream stops early (Ctrl-C, or the caller closes the generator), each alarm without an
    outcome is logged as a warning naming its artifact, so it can be submitted by hand.
    """
    submitter = (
        None if submit is None else _Submitter(submit, attempts=submit_attempts, sleep=sleep)
    )
    try:
        yield from _events(chunks, monitor, output_directory, submitter)
    finally:
        for path in submitter.unreported() if submitter is not None else ():
            logger.warning("alarm not submitted before exit; submit %s manually", path)


def _events(
    chunks: Iterable[np.ndarray],
    monitor: Monitor,
    output_directory: str | Path,
    submitter: _Submitter | None,
) -> Iterator[dict[str, Any]]:
    for chunk in chunks:
        for event in monitor.feed(chunk):
            if "artifact" in event:
                artifact = event.pop("artifact")
                destination = Path(output_directory)
                destination.mkdir(parents=True, exist_ok=True)
                path = destination / f"{artifact['artifact_id']}.json"
                path.write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")
                artifact["artifact_path"] = str(path.resolve())
                event["artifact_path"] = artifact["artifact_path"]
                if submitter is not None:
                    event["submission"] = (
                        "queued"
                        if submitter.offer(artifact)
                        else {"error": "submission queue is full; submit the artifact manually"}
                    )
            yield event
        if submitter is not None:
            yield from submitter.finished()
    if submitter is not None:
        yield from submitter.close()


def main() -> None:
    settings = load_runtime_settings("fabguard-monitor")
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("source", help="a WAV file, or - for raw s16le mono PCM on stdin")
    parser.add_argument("--rate", type=int, default=SAMPLE_RATE_HZ, help="stdin sample rate")
    parser.add_argument("--channel", type=int, default=0, help="WAV channel to monitor")
    parser.add_argument("--modality", choices=["vibration", "audio"], default="audio")
    parser.add_argument("--baseline-seconds", type=float, default=120.0)
    parser.add_argument("--machine", default="machine-1", help="opaque label for evidence")
    parser.add_argument("--output-dir", default=settings.artifact_root)
    parser.add_argument("--submit", action="store_true", help="submit alarms using env settings")
    args = parser.parse_args()
    if not math.isfinite(args.baseline_seconds):
        parser.error("--baseline-seconds must be a finite number")
    submit = None
    if args.submit:
        if args.modality != "vibration":
            parser.error("--submit needs --modality vibration; investigations read vibration")
        producer_token = settings.producer_token
        if not producer_token:
            parser.error("FABGUARD_PRODUCER_TOKEN is required with --submit")
        from fabguard.replay import register_and_submit

        try:
            database_url = settings.require_database_url()
        except ConfigurationError as exc:
            exit_on_configuration_error("fabguard-monitor", exc)

        def submit(artifact: dict[str, Any]) -> dict[str, Any]:
            return register_and_submit(
                artifact,
                database_url=database_url,
                api_url=settings.api_url,
                api_token=producer_token,
                artifact_root=settings.artifact_root,
                graph_version=settings.graph_version,
                prompt_version=settings.prompt_version,
            )

    chunks = (
        read_pcm(sys.stdin.buffer, args.rate)
        if args.source == "-"
        else read_wav(args.source, args.channel)
    )
    try:
        monitor = Monitor(
            baseline_seconds=args.baseline_seconds, modality=args.modality, source=args.machine
        )
    except InsufficientBaseline as exc:
        parser.error(f"--baseline-seconds is too short: {exc}")
    events = run(chunks, monitor, output_directory=args.output_dir, submit=submit)
    # A service manager, docker stop and timeout all send SIGTERM: end the way Ctrl-C does.
    previous = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        for event in events:
            print(json.dumps(event), flush=True)
    except KeyboardInterrupt:
        # Closing the stream now, not whenever it is collected, logs the alarms not submitted.
        events.close()
    finally:
        signal.signal(signal.SIGTERM, previous)
    if monitor.model is None:
        sys.exit(f"stream ended after {len(monitor.baseline)} of {monitor.needed} baseline windows")


if __name__ == "__main__":
    main()

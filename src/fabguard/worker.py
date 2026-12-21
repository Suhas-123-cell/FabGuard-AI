"""Single-process worker with database leases and per-incident locks."""

from __future__ import annotations

import argparse
import json
import logging
import random
import signal
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from .config import ConfigurationError, RuntimeSettings, load_runtime_settings
from .graph import (
    AudioEvidence,
    GraphRunContext,
    InvestigationGraph,
    InvestigationInput,
    InvestigationResult,
    QualityStatus,
    TelemetryEvidence,
    build_langgraph,
    pooled_postgres_saver,
)
from .llm import LocalTemplateLLM, OpenAICompatibleLLM, ProviderConfigurationError
from .observability import Heartbeat, WorkerMetrics, configure_logging, start_worker_http_server
from .resilience import is_configuration_error, is_infrastructure_error
from .retrieval import (
    InMemoryRetriever,
    Retriever,
    ingest_documents,
    load_reference_corpus,
    postgres_retriever,
    resolve_search_mode,
    verify_indexed_embedder,
)
from .storage import Database, LeaseLost

logger = logging.getLogger(__name__)

# Delays that keep a delivery out of the queue so it neither spins nor hides younger ones.
RETRY_BACKOFF_SECONDS = 5.0  # doubled per attempt, capped at MAX_BACKOFF_SECONDS
CONTENDED_DELAY_SECONDS = 5.0
INFRASTRUCTURE_DELAY_SECONDS = 15.0
# A rejected API key or model name stays broken until an operator acts; do not hammer the provider.
CONFIGURATION_DELAY_SECONDS = 300.0
MAX_BACKOFF_SECONDS = 60.0
# How long the loop keeps retrying in this process while every poll fails on infrastructure
# (database or provider unreachable). Both connection pools replace dead connections, so a
# restart, a failover or a short outage needs no new process, and the worker is claiming again
# within INFRASTRUCTURE_RETRY_CAP_SECONDS of the database coming back. Past this long the
# process exits non-zero and its supervisor starts a fresh one, in case the fault is in this
# process. An exit on every short outage would hand the recovery time to the supervisor's
# restart back-off (up to 5 minutes under the kubelet).
MAX_INFRASTRUCTURE_OUTAGE_SECONDS = 300.0
INFRASTRUCTURE_RETRY_CAP_SECONDS = 10.0
# Infrastructure failures do not spend an attempt, so something else must end a delivery that
# can never succeed (a payload the provider rejects every time). After this many releases it is
# dead-lettered and its revision fails: about 12 minutes of outage at the 15 s delay, but 4 hours
# for a rejected API key (300 s delay), which an operator must fix anyway.
MAX_INFRASTRUCTURE_RELEASES = 50


class ShutdownRequested(Exception):
    """Raised at a safe boundary to hand the in-flight delivery back for another worker."""


class ShutdownSignal:
    """Thread-safe shutdown flag with a grace period for the in-flight investigation.

    The first ``request()`` starts the grace clock. Until it runs out, the current
    investigation may finish normally; afterwards it is interrupted at the next
    ownership check (a graph-node boundary) and its delivery is released.
    """

    def __init__(self, grace_seconds: float = 20.0):
        self.grace_seconds = grace_seconds
        self._event = threading.Event()
        self._deadline: float | None = None

    def request(self) -> None:
        if not self._event.is_set():
            self._deadline = time.monotonic() + self.grace_seconds
            self._event.set()

    @property
    def requested(self) -> bool:
        return self._event.is_set()

    @property
    def grace_expired(self) -> bool:
        return self._deadline is not None and time.monotonic() >= self._deadline

    def wait(self, timeout: float) -> bool:
        return self._event.wait(timeout)


class OwnershipGuard(Protocol):
    """Raises ``LeaseLost`` when the delivery is no longer this worker's.

    With ``interruptible`` (the default) it also raises ``ShutdownRequested`` once the shutdown
    grace period is over. Pass ``interruptible=False`` where stopping would lose finished work.
    """

    def __call__(self, *, interruptible: bool = True) -> None: ...


class InvestigationRunner(Protocol):
    def __call__(
        self,
        incident: Mapping[str, Any],
        investigation: Mapping[str, Any],
        *,
        ensure_owned: OwnershipGuard,
    ) -> None: ...


@dataclass(frozen=True)
class WorkerResult:
    outcome: str
    incident_id: str | None = None
    event_id: str | None = None


class InvestigationWorker:
    """Claim one delivery and resume its graph revision synchronously.

    The runner must use the persisted ``thread_id`` and
    ``checkpoint_namespace`` supplied in investigation state. It is
    intentionally not retried inside this class; the event lease is released
    and the next claim resumes through the graph checkpointer.
    """

    def __init__(
        self,
        database: Database,
        runner: InvestigationRunner,
        *,
        worker_id: str | None = None,
        lease_seconds: int = 120,
        max_attempts: int = 3,
        shutdown: ShutdownSignal | None = None,
        metrics: WorkerMetrics | None = None,
        heartbeat: Callable[[], None] | None = None,
        retry_backoff_seconds: float = 0.0,
        contended_delay_seconds: float = 0.0,
        infrastructure_delay_seconds: float = 0.0,
        configuration_delay_seconds: float = 0.0,
        max_infrastructure_releases: int = MAX_INFRASTRUCTURE_RELEASES,
    ):
        self.max_infrastructure_releases = max_infrastructure_releases
        self.heartbeat = heartbeat or (lambda: None)
        self.retry_backoff_seconds = retry_backoff_seconds
        self.contended_delay_seconds = contended_delay_seconds
        self.infrastructure_delay_seconds = infrastructure_delay_seconds
        self.configuration_delay_seconds = configuration_delay_seconds
        self.shutdown = shutdown or ShutdownSignal()
        self.metrics = metrics or WorkerMetrics()
        self.database = database
        self.runner = runner
        self.worker_id = worker_id or f"{socket.gethostname()}:{uuid.uuid4().hex[:12]}"
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts

    def run_once(self) -> WorkerResult:
        self.heartbeat()
        try:
            event = self.database.claim_event(
                self.worker_id, lease_seconds=self.lease_seconds, max_attempts=self.max_attempts
            )
        except Exception as exc:
            if not is_infrastructure_error(exc):
                raise
            logger.error("could not claim a delivery", exc_info=True)
            self.metrics.investigations.labels("infrastructure_error").inc()
            return WorkerResult("infrastructure_error")
        finally:
            self.heartbeat()
        if event is None:
            return WorkerResult("idle")
        investigation: Mapping[str, Any] | None = None
        run_started: float | None = None
        try:
            with self.database.incident_lock(event.incident_id) as lock_connection:
                if lock_connection is None:
                    # Another worker holds the incident; waiting is not a failed attempt.
                    self.database.release_event(
                        event.id,
                        self.worker_id,
                        "incident is locked",
                        delay_seconds=self.contended_delay_seconds,
                    )
                    return self._finish("contended", event, run_started)

                def ensure_owned(*, interruptible: bool = True) -> None:
                    self.heartbeat()
                    try:
                        lock_connection.execute(text("SELECT 1")).scalar_one()
                    except SQLAlchemyError as exc:
                        raise LeaseLost("incident lock connection was lost") from exc
                    # Renewing doubles as the ownership check. Each node boundary restarts the
                    # lease clock, so only one node (not the whole run) must fit inside it.
                    if not self.database.renew_lease(
                        event.id, self.worker_id, lease_seconds=self.lease_seconds
                    ):
                        raise LeaseLost("event lease is no longer owned")
                    # The graph makes this interruptible call before each node, when the
                    # previous node's checkpoint is already saved, so stopping there loses no
                    # work. Its check after a node is not interruptible: that node's output is
                    # not saved yet and stopping would repeat the call on resume.
                    if interruptible and self.shutdown.grace_expired:
                        raise ShutdownRequested("worker is shutting down")

                ensure_owned()
                incident = self.database.get_incident(event.incident_id)
                investigation = self.database.get_investigation_revision(
                    event.incident_id, event.investigation_revision
                )
                if investigation["status"] == "completed":
                    # Report already saved by an earlier attempt; only the delivery is open.
                    self.database.finish_event(event.id, self.worker_id)
                    return WorkerResult("completed", event.incident_id, event.id)
                if investigation["status"] == "failed":
                    raise RuntimeError("investigation revision is terminally failed")
                self.database.mark_investigation_running(investigation["id"])
                run_started = time.monotonic()
                self.runner(incident, investigation, ensure_owned=ensure_owned)
                completed = self.database.get_investigation_revision(
                    event.incident_id, event.investigation_revision
                )
                if completed["status"] != "completed":
                    raise RuntimeError("runner returned without saving a terminal report")
                # A session-level advisory lock disappears with its connection. Validate that
                # connection before publishing completion. A saved report is never discarded
                # for shutdown, so this last check is not interruptible.
                ensure_owned(interruptible=False)
                self.database.finish_event(event.id, self.worker_id)
            return self._finish(self._report_outcome(event), event, run_started, "completed")
        except ShutdownRequested:
            try:
                self.database.release_event(
                    event.id, self.worker_id, "worker shutdown requested before completion"
                )
            except LeaseLost:
                return self._finish("lease_lost", event, run_started)
            except Exception as bookkeeping_exc:
                return self._bookkeeping_failed(bookkeeping_exc, event, run_started)
            return self._finish("released", event, run_started)
        except LeaseLost:
            return self._finish("lease_lost", event, run_started)
        except Exception as exc:
            if is_infrastructure_error(exc):
                return self._release_for_infrastructure(exc, event, run_started)
            return self._record_failure(exc, event, run_started)

    def _record_failure(
        self, exc: Exception, event: Any, run_started: float | None
    ) -> WorkerResult:
        """Spend the attempt; a delivery that goes dead fails its revision in that transaction."""
        try:
            status = self.database.fail_event(
                event.id,
                self.worker_id,
                str(exc),
                max_attempts=self.max_attempts,
                retry_delay_seconds=min(
                    MAX_BACKOFF_SECONDS,
                    self.retry_backoff_seconds * 2 ** max(event.attempts - 1, 0),
                ),
            )
        except LeaseLost:
            return self._finish("lease_lost", event, run_started)
        except Exception as bookkeeping_exc:
            return self._bookkeeping_failed(bookkeeping_exc, event, run_started)
        if status == "completed":
            return self._completed_despite(exc, event, run_started)
        logger.warning(
            "investigation attempt failed",
            exc_info=exc,
            extra={
                "incident_id": event.incident_id,
                "event_id": event.id,
                "attempt": event.attempts,
                "delivery_status": status,
                "error": type(exc).__name__,
                "error_message": str(exc)[:500],
            },
        )
        return self._finish("dead" if status == "dead" else "failed", event, run_started, "failed")

    def _bookkeeping_failed(
        self, exc: Exception, event: Any, run_started: float | None
    ) -> WorkerResult:
        """The database failed while recording an outcome.

        A connection-class error is an infrastructure error like any other: report it so the
        loop backs off and eventually exits, rather than crashing with a traceback. The lease
        simply expires and the delivery is reclaimed with its attempt accounting intact.
        Anything else is a bug and propagates.
        """
        if not is_infrastructure_error(exc):
            raise exc
        logger.error(
            "could not record the delivery outcome; its lease will expire",
            exc_info=exc,
            extra={"incident_id": event.incident_id, "event_id": event.id},
        )
        return self._finish("infrastructure_error", event, run_started)

    def _release_for_infrastructure(
        self, exc: Exception, event: Any, run_started: float | None
    ) -> WorkerResult:
        """A lost connection or provider outage is not the incident's fault.

        Hand the delivery back without spending an attempt and keep it out of the queue for a
        while, until it has been handed back ``max_infrastructure_releases`` times: then it is
        dead-lettered and its revision fails, so a reviewer sees an end state instead of an
        incident that is "investigating" forever. If the database itself is unreachable the
        release fails too; the lease then simply expires and the delivery is reclaimed (attempt
        accounting still protects it).
        """
        logger.error(
            "infrastructure error during investigation; delivery released",
            exc_info=True,
            extra={
                "incident_id": event.incident_id,
                "event_id": event.id,
                "error": type(exc).__name__,
                "error_message": str(exc)[:500],
            },
        )
        delay = self.infrastructure_delay_seconds
        if is_configuration_error(exc):
            delay = max(delay, self.configuration_delay_seconds)
        try:
            status = self.database.release_event_for_infrastructure(
                event.id,
                self.worker_id,
                f"infrastructure error: {type(exc).__name__}: {str(exc)[:200]}",
                max_releases=self.max_infrastructure_releases,
                delay_seconds=delay,
            )
        except LeaseLost:
            return self._finish("lease_lost", event, run_started)
        except Exception:
            logger.error("could not release the delivery; its lease will expire", exc_info=True)
            return self._finish("infrastructure_error", event, run_started)
        if status == "completed":
            return self._completed_despite(exc, event, run_started)
        if status == "dead":
            logger.error(
                "delivery dead-lettered after repeated infrastructure errors",
                extra={"incident_id": event.incident_id, "event_id": event.id},
            )
            return self._finish("dead", event, run_started, "failed")
        return self._finish("infrastructure_error", event, run_started)

    def _completed_despite(
        self, exc: Exception, event: Any, run_started: float | None
    ) -> WorkerResult:
        """The last allowed attempt errored after its report was saved; the report stands."""
        logger.warning(
            "delivery completed: its report was saved before the final error",
            extra={
                "incident_id": event.incident_id,
                "event_id": event.id,
                "error": type(exc).__name__,
                "error_message": str(exc)[:500],
            },
        )
        return self._finish(self._report_outcome(event), event, run_started, "completed")

    def _report_outcome(self, event: Any) -> str:
        """``ready_for_review`` or ``insufficient_evidence`` for the report this run saved."""
        try:
            reports = self.database.get_incident(event.incident_id)["reports"]
            status = next(
                r["status"] for r in reports if r["revision"] == event.investigation_revision
            )
        except (StopIteration, SQLAlchemyError):
            return "ready_for_review"
        return "ready_for_review" if status == "ready" else "insufficient_evidence"

    def _finish(
        self,
        outcome: str,
        event: Any,
        run_started: float | None,
        result_outcome: str | None = None,
    ) -> WorkerResult:
        """Record metrics and shape the result.

        ``outcome`` is the metric label; ``result_outcome`` is the stable ``WorkerResult``
        value (``completed``/``failed``) when the two differ.
        """
        self.metrics.investigations.labels(outcome).inc()
        if run_started is not None:
            self.metrics.investigation_duration.observe(time.monotonic() - run_started)
        return WorkerResult(result_outcome or outcome, event.incident_id, event.id)


class RuntimeGraphRunner:
    """Translate a replay artifact into checkpointed graph state and save its report."""

    def __init__(
        self,
        database: Database,
        graph: Any,
        *,
        graph_version: str | None = None,
        prompt_version: str | None = None,
        audio_enabled: bool = True,
    ):
        self.database = database
        self.graph = graph
        self.graph_version = graph_version
        self.prompt_version = prompt_version
        self.audio_enabled = audio_enabled

    def __call__(
        self,
        incident: Mapping[str, Any],
        investigation: Mapping[str, Any],
        *,
        ensure_owned: OwnershipGuard | None = None,
    ) -> None:
        context = GraphRunContext(
            ensure_owned,
            attempt_started=time.monotonic(),
            confirm_owned=(
                None if ensure_owned is None else partial(ensure_owned, interruptible=False)
            ),
        )
        artifact_path = self.database.resolve_artifact(
            incident["evidence_artifact_id"], incident_id=incident["id"]
        )
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        prediction = artifact["prediction"]
        if artifact.get("model_version") != incident["model_version"]:
            raise ValueError("artifact model version does not match the incident envelope")
        if artifact.get("preprocessing_version") != incident["evidence_version"]:
            raise ValueError("artifact evidence version does not match the incident envelope")
        if self.graph_version and investigation["graph_version"] != self.graph_version:
            raise ValueError("pinned graph version is not available in this worker")
        if self.prompt_version and investigation["prompt_version"] != self.prompt_version:
            raise ValueError("pinned prompt version is not available in this worker")
        for field in ("score", "threshold", "decision"):
            if prediction.get(field) != incident["prediction"].get(field):
                raise ValueError(
                    f"artifact prediction {field} does not match the incident envelope"
                )
        if artifact.get("evaluation_scope") != incident["prediction"].get("evaluation_scope"):
            raise ValueError("artifact evaluation scope does not match the incident envelope")
        selected_index = prediction["selected_window_index"]
        if not isinstance(selected_index, int) or not 0 <= selected_index < len(
            artifact["windows"]
        ):
            raise ValueError("selected window index is outside the replay evidence")
        selected = artifact["windows"][selected_index]
        if (
            selected.get("anomaly_score", prediction["score"]) != prediction["score"]
            or selected.get("threshold", prediction["threshold"]) != prediction["threshold"]
        ):
            raise ValueError("selected window does not match the incident prediction")
        vibration_quality = artifact["quality"]["vibration"]
        audio_quality = artifact["quality"]["audio"]
        evidence = InvestigationInput(
            incident_id=incident["id"],
            quality=QualityStatus(
                valid=bool(vibration_quality["is_usable"]),
                reasons=tuple(vibration_quality["issues"]),
            ),
            telemetry=TelemetryEvidence(
                artifact_id=incident["evidence_artifact_id"],
                window_start_seconds=selected["start_sample"] / artifact["sample_rate_hz"],
                window_end_seconds=selected["end_sample"] / artifact["sample_rate_hz"],
                features=selected["vibration_features"],
                preprocessing_version=artifact["preprocessing_version"],
                model_version=artifact["model_version"],
                anomaly_score=prediction["score"],
                threshold=prediction["threshold"],
                abnormal=prediction["decision"] == "abnormal",
                evaluation_scope=artifact["evaluation_scope"],
            ),
            audio=AudioEvidence(
                artifact_id=f"{incident['evidence_artifact_id']}.audio",
                usable=bool(audio_quality["is_usable"]),
                quality_reasons=tuple(audio_quality["issues"]),
                findings=selected["audio_features"],
                preprocessing_version=artifact["preprocessing_version"],
            ),
            audio_policy_enabled=(
                self.audio_enabled and artifact["feature_policy"] in {"audio", "fusion"}
            ),
            applicability=("general", "uored"),
            evidence_version=incident["evidence_version"],
            prompt_version=investigation["prompt_version"],
        )
        configuration = {
            "configurable": {"thread_id": investigation["thread_id"]},
            "recursion_limit": 20,
        }
        saved = self.graph.get_state(configuration)
        revision = int(investigation["revision"])
        if saved.values.get("investigation_revision") == revision:
            if saved.values.get("request") != evidence.model_dump(mode="json"):
                raise ValueError("checkpoint evidence does not match the pinned revision")
            # A saved terminal result may still need its report transaction.
            state = (
                saved.values
                if not saved.next
                else self.graph.invoke(
                    None,
                    config=configuration,
                    context=context,
                    durability="sync",
                )
            )
        else:
            if saved.values.get("investigation_revision", 0) > revision:
                raise ValueError("checkpoint has advanced beyond this investigation revision")
            # Root checkpoint_ns is reserved for LangGraph subgraphs and is
            # normalized to ''. Keep the stable incident thread, and reset all
            # node-owned outputs only for an explicit fresh revision.
            state = self.graph.invoke(
                {
                    "request": evidence.model_dump(mode="json"),
                    "investigation_revision": revision,
                    "started_at_epoch": time.time(),
                    "initial_passages": [],
                    "refined_passages": [],
                    "decision": {},
                    "report": {},
                    "failure": "",
                    "retrieval_count": 0,
                    "llm_call_count": 0,
                    "trace": [],
                    "result": {},
                },
                config=configuration,
                context=context,
                durability="sync",
            )
        if not state.get("result"):
            raise RuntimeError("investigation paused before a terminal report")
        result = InvestigationResult.model_validate(state["result"])
        report = result.report.model_dump(mode="json")
        ticket = report.pop("ticket_draft")
        content = {
            **report,
            "trace": list(result.trace),
            "verification": result.verification.model_dump(mode="json"),
            "initial_passages": [
                passage.model_dump(mode="json") for passage in result.initial_passages
            ],
            "refined_passages": [
                passage.model_dump(mode="json") for passage in result.refined_passages
            ],
            "retrieval_count": result.retrieval_count,
            "llm_call_count": result.llm_call_count,
        }
        if ensure_owned:
            ensure_owned()
        self.database.save_report(
            incident["id"],
            revision=int(investigation["revision"]),
            status="ready" if result.status == "ready_for_review" else "insufficient_evidence",
            content=content,
            ticket_draft=ticket if result.status == "ready_for_review" else None,
        )


def _load_retriever(path: str | Path) -> InMemoryRetriever:
    return InMemoryRetriever(ingest_documents(load_reference_corpus(path)))


def install_signal_handlers(shutdown: ShutdownSignal) -> Callable[[], None]:
    """Turn SIGTERM/SIGINT into a graceful-shutdown request; returns a restore function."""

    def handler(signum: int, _frame: object) -> None:
        shutdown.request()
        # Logging from a signal handler is safe here: it only runs between bytecodes of
        # the main thread, and the handler does no I/O beyond one log record.
        logger.info(
            "shutdown requested",
            extra={"signal": signal.Signals(signum).name, "grace_s": shutdown.grace_seconds},
        )

    previous = {s: signal.signal(s, handler) for s in (signal.SIGTERM, signal.SIGINT)}

    def restore() -> None:
        for number, old in previous.items():
            signal.signal(number, old)

    return restore


def run_loop(
    worker: InvestigationWorker,
    shutdown: ShutdownSignal,
    *,
    poll_seconds: float,
    once: bool,
    emit: Callable[[WorkerResult], None],
    max_outage_seconds: float = MAX_INFRASTRUCTURE_OUTAGE_SECONDS,
    monotonic: Callable[[], float] = time.monotonic,
) -> int:
    """Claim deliveries until ``once`` completes or shutdown is requested; return exit code.

    After a shutdown request no new delivery is claimed. Every pause is interruptible, so
    SIGTERM never waits out a poll interval. Anything other than a completed delivery pauses
    briefly (with jitter) so a failing or contended delivery cannot turn the loop into a
    busy spin. While polls fail on infrastructure the loop stays in this process and retries
    with a pause that doubles up to ``INFRASTRUCTURE_RETRY_CAP_SECONDS``. Only when nothing
    but infrastructure errors has happened for ``max_outage_seconds`` does the process end
    with exit code 1, so the supervisor starts a fresh one.
    """

    consecutive_infrastructure_errors = 0
    outage_started = 0.0
    while not shutdown.requested:
        result = worker.run_once()
        emit(result)
        if result.outcome == "infrastructure_error":
            if consecutive_infrastructure_errors == 0:
                outage_started = monotonic()
                logger.warning("infrastructure unreachable; retrying in this process")
            consecutive_infrastructure_errors += 1
            outage_seconds = monotonic() - outage_started
            if once or outage_seconds >= max_outage_seconds:
                logger.error(
                    "exiting after infrastructure errors",
                    extra={
                        "consecutive_errors": consecutive_infrastructure_errors,
                        "outage_s": round(outage_seconds, 1),
                    },
                )
                return 1
        else:
            if consecutive_infrastructure_errors:
                logger.info(
                    "infrastructure reachable again",
                    extra={
                        "consecutive_errors": consecutive_infrastructure_errors,
                        "outage_s": round(monotonic() - outage_started, 1),
                    },
                )
            consecutive_infrastructure_errors = 0
        if once:
            return 0
        if result.outcome == "completed":
            continue
        pause = max(0.1, poll_seconds)
        if consecutive_infrastructure_errors:
            pause = min(
                max(pause, INFRASTRUCTURE_RETRY_CAP_SECONDS),
                pause * 2 ** min(consecutive_infrastructure_errors, 10),
            )
        shutdown.wait(pause * (1 + 0.25 * random.random()))  # jitter, not security
    return 0


def _build_llm(settings: RuntimeSettings, shutdown: ShutdownSignal):
    """The configured model client; ``ConfigurationError`` for settings that cannot work."""
    if settings.llm_timeout_seconds * 4 > settings.run_deadline_seconds - 10:
        raise ConfigurationError("LLM timeout/retry budget exceeds the investigation deadline")
    if settings.llm_provider == "offline":
        return LocalTemplateLLM()
    if not settings.llm_api_key:
        raise ConfigurationError(
            "FABGUARD_LLM_API_KEY is required for the configured provider "
            f"({settings.llm_provider}); set it, or set FABGUARD_LLM_PROVIDER=offline"
        )
    return OpenAICompatibleLLM(
        api_key=settings.llm_api_key,
        model=settings.llm_model,
        base_url=settings.llm_base_url,
        timeout_seconds=settings.llm_timeout_seconds,
        # After SIGTERM a failed call is not retried, so one graph node costs at most one
        # timeout: the worst case stop time is grace + one LLM timeout.
        should_stop=lambda: shutdown.requested,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="claim at most one event")
    parser.add_argument("--poll-seconds", type=float, default=1.0)
    parser.add_argument("--references", default="references/corpus.json")
    parser.add_argument("--retrieval", choices=("postgres", "memory"), default="postgres")
    parser.add_argument("--adaptive", action="store_true")
    args = parser.parse_args()
    settings = load_runtime_settings("fabguard-worker")
    configure_logging(
        settings.log_format,
        # Per-node latency lines are INFO; keep them behind FABGUARD_TRACE_NODES.
        settings.log_level,
        secrets=[
            settings.llm_api_key,
            settings.producer_token,
            settings.analyst_token,
            settings.reviewer_token,
        ],
    )
    if not settings.trace_nodes:
        logging.getLogger("fabguard.graph").setLevel(logging.WARNING)
    shutdown = ShutdownSignal(settings.worker_shutdown_grace_seconds)
    try:
        database_url = settings.require_database_url()
        llm = _build_llm(settings, shutdown)
    except (ConfigurationError, ProviderConfigurationError) as exc:
        # An operator mistake, not a crash: one line and a distinct exit code, no traceback.
        print(f"fabguard-worker: configuration error: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(2) from None
    database = Database(database_url, artifact_root=settings.artifact_root)
    retriever: Retriever
    if args.retrieval == "postgres":
        # Fail at startup, not as silently worse retrieval, if init and worker disagree.
        verify_indexed_embedder(database_url, settings.embedder)
        search_mode = resolve_search_mode(settings.retrieval_mode, settings.embedder)
        logger.info(
            "reference retrieval mode %s (FABGUARD_RETRIEVAL_MODE=%s, embedder %s)",
            search_mode,
            settings.retrieval_mode,
            settings.embedder,
            extra={
                "retrieval_mode": search_mode,
                "retrieval_mode_setting": settings.retrieval_mode,
                "embedder": settings.embedder,
            },
        )
        retriever = postgres_retriever(database_url, mode=search_mode)
    else:
        retriever = _load_retriever(args.references)
    investigation = InvestigationGraph(
        retriever=retriever,
        llm=llm,
        adaptive=args.adaptive,
        deadline_seconds=settings.run_deadline_seconds,
        trace_nodes=settings.trace_nodes,
    )
    metrics = WorkerMetrics(database)
    # The loop beats at every poll and every graph-node boundary, so the longest quiet spell
    # is one blocking node (bounded by the LLM timeout). The margin covers a slow database.
    heartbeat = Heartbeat(
        max(settings.run_deadline_seconds + 60, 2 * MAX_BACKOFF_SECONDS), gauge=metrics.last_poll
    )
    metrics_server = None
    if settings.worker_metrics_port:
        metrics_server, _ = start_worker_http_server(
            settings.worker_metrics_port, metrics.registry, heartbeat
        )
        logger.info(
            "worker http listening (/metrics, /livez)",
            extra={"port": settings.worker_metrics_port},
        )
    restore_signals = install_signal_handlers(shutdown)

    def emit(result: WorkerResult) -> None:
        if args.once:
            # Stable machine-readable line for scripts; the loop logs instead.
            print(json.dumps(asdict(result)), flush=True)
        else:
            logger.log(
                logging.DEBUG if result.outcome == "idle" else logging.INFO,
                "worker result",
                extra={
                    "outcome": result.outcome,
                    "incident_id": result.incident_id,
                    "event_id": result.event_id,
                },
            )

    try:
        # fabguard-init creates the checkpoint tables as the owner. The worker's role has no DDL
        # privilege, so it must not run saver.setup(): its CREATE TABLE IF NOT EXISTS needs CREATE
        # on the schema even when the table exists.
        with pooled_postgres_saver(settings.checkpoint_url) as saver:
            runner = RuntimeGraphRunner(
                database,
                build_langgraph(investigation, checkpointer=saver),
                graph_version=settings.graph_version,
                prompt_version=settings.prompt_version,
                audio_enabled=settings.audio_enabled,
            )
            worker = InvestigationWorker(
                database,
                runner,
                lease_seconds=settings.run_deadline_seconds + 30,
                shutdown=shutdown,
                metrics=metrics,
                heartbeat=heartbeat.beat,
                retry_backoff_seconds=RETRY_BACKOFF_SECONDS,
                contended_delay_seconds=CONTENDED_DELAY_SECONDS,
                infrastructure_delay_seconds=INFRASTRUCTURE_DELAY_SECONDS,
                configuration_delay_seconds=CONFIGURATION_DELAY_SECONDS,
            )
            exit_code = run_loop(
                worker, shutdown, poll_seconds=args.poll_seconds, once=args.once, emit=emit
            )
    finally:
        restore_signals()
        if metrics_server is not None:
            metrics_server.shutdown()
            metrics_server.server_close()
        database.engine.dispose()
    logger.info("worker stopped", extra={"exit_code": exit_code})
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()

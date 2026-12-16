"""Logging, request ids and Prometheus metrics shared by the API and the worker.

Metrics use a private ``CollectorRegistry`` per process object (never the global
default) so tests and multiple apps in one interpreter cannot see each other's
counters. Labels are bounded: HTTP series use the route *template*, never the raw
path, and every domain label value below is one that the code can really produce.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from datetime import UTC, datetime
from socketserver import ThreadingMixIn
from typing import Any, Literal
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    ProcessCollector,
    disable_created_metrics,
    make_wsgi_app,
)
from prometheus_client.core import GaugeMetricFamily
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .storage import Database, event_deliveries, utcnow

# Drop the per-series *_created timestamps: they double the scrape size and nothing uses them.
disable_created_metrics()

# --------------------------------------------------------------------------- request ids

REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "fabguard_request_id", default=None
)


def resolve_request_id(supplied: str | None) -> str:
    """Honour a well-formed caller id; otherwise mint one.

    The character whitelist stops a caller from injecting newlines or JSON into logs.
    """

    if supplied and _REQUEST_ID_RE.fullmatch(supplied):
        return supplied
    return uuid.uuid4().hex


# --------------------------------------------------------------------------- logging

_STANDARD_RECORD_FIELDS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
    "request_id",
    # uvicorn adds an ANSI-coloured copy of every message; it only pollutes JSON logs.
    "color_message",
}
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_URL_PASSWORD_RE = re.compile(r"(://[^:/\s@\"']+:)[^@/\s\"']+(@)")
_MIN_SECRET_LENGTH = 8
_HANDLER_MARK = "_fabguard_handler"


class _Redactor:
    """Scrub bearer tokens, URL passwords and registered secret values from log text."""

    def __init__(self, secrets: Iterable[str | None] = ()):
        self.secrets = sorted(
            {value for value in secrets if value and len(value) >= _MIN_SECRET_LENGTH},
            key=len,
            reverse=True,
        )

    def __call__(self, text: str) -> str:
        text = _BEARER_RE.sub(r"\1 [REDACTED]", text)
        text = _URL_PASSWORD_RE.sub(r"\1[REDACTED]\2", text)
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
            # JSON-escaped form, for secrets containing quotes or backslashes.
            escaped = json.dumps(secret)[1:-1]
            if escaped != secret:
                text = text.replace(escaped, "[REDACTED]")
        return text


def _extras(record: logging.LogRecord) -> dict[str, Any]:
    return {k: v for k, v in record.__dict__.items() if k not in _STANDARD_RECORD_FIELDS}


class JsonFormatter(logging.Formatter):
    def __init__(self, redact: _Redactor):
        super().__init__()
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        request_id = request_id_var.get()
        if request_id:
            payload["request_id"] = request_id
        payload.update(_extras(record))
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return self._redact(json.dumps(payload, default=str))


class TextFormatter(logging.Formatter):
    def __init__(self, redact: _Redactor):
        super().__init__("%(asctime)s %(levelname)s %(name)s %(message)s")
        self._redact = redact

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        fields = {"request_id": request_id_var.get(), **_extras(record)}
        suffix = " ".join(f"{key}={value}" for key, value in fields.items() if value is not None)
        return self._redact(f"{line} {suffix}" if suffix else line)


def configure_logging(
    fmt: Literal["json", "text"] = "text",
    level: str = "INFO",
    *,
    secrets: Iterable[str | None] = (),
    stream: Any = None,
) -> None:
    """Install one stdout handler on the root logger; safe to call repeatedly."""

    redact = _Redactor(secrets)
    handler = logging.StreamHandler(stream or sys.stdout)
    setattr(handler, _HANDLER_MARK, True)
    handler.setFormatter(JsonFormatter(redact) if fmt == "json" else TextFormatter(redact))
    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_MARK, False):
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())
    # Route uvicorn's own records through the same handler; request logging is done by
    # RequestContextMiddleware, so uvicorn's access log would only duplicate it.
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    for noisy in ("httpx", "httpx2", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# --------------------------------------------------------------------------- metrics

# Label values that the code can produce; they are pre-created at zero so rate() works
# from the first scrape. Tests assert that each one is reachable.
EVENT_RESULTS = ("created", "duplicate", "conflict", "not_found", "rejected")
APPROVAL_RESULTS = ("created", "duplicate", "stale_revision", "conflict", "not_found", "rejected")
INVESTIGATION_OUTCOMES = (
    "ready_for_review",
    "insufficient_evidence",
    "failed",
    "dead",
    "lease_lost",
    "contended",
    "released",
    "infrastructure_error",
)
_HTTP_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
# Requests whose path matches no route (404 for an unknown path) share one label value, so
# a scanner cannot create new series.
UNMATCHED_ROUTE = "unmatched"
METRICS_PATH = "/metrics"
# The API stores the authenticated caller here (never the token) so the access log can say who.
CALLER_SCOPE_KEY = "fabguard.caller"


class DeadlineExceeded(TimeoutError):
    """A bounded call did not finish in time (or too many earlier calls are still stuck)."""


class BoundedCall:
    """Run a blocking call on a daemon thread and give up after ``timeout`` seconds.

    A database that accepts TCP connections but never answers (network black hole, paused
    VM) would otherwise hang readiness probes and metric scrapes. At most ``max_stuck``
    calls may be outstanding, so repeated probes cannot pile up threads; extra calls fail
    fast. Daemon threads never block interpreter exit.
    """

    def __init__(self, timeout: float, max_stuck: int = 4):
        self.timeout = timeout
        self._slots = threading.BoundedSemaphore(max_stuck)

    def __call__[T](self, function: Callable[[], T]) -> T:
        if not self._slots.acquire(blocking=False):
            raise DeadlineExceeded("earlier calls are still blocked")
        outcome: dict[str, Any] = {}
        done = threading.Event()

        def target() -> None:
            try:
                outcome["value"] = function()
            except BaseException as exc:  # re-raised in the caller's thread
                outcome["error"] = exc
            finally:
                done.set()
                self._slots.release()

        threading.Thread(target=target, daemon=True, name="fabguard-bounded-call").start()
        if not done.wait(self.timeout):
            raise DeadlineExceeded(f"no answer within {self.timeout:g}s")
        if "error" in outcome:
            raise outcome["error"]
        return outcome["value"]


class _PendingDeliveries:
    """Computes ``fabguard_deliveries_pending`` at scrape time.

    If the database is unreachable the sample is omitted rather than failing the scrape.
    """

    def __init__(self, database: Database, timeout: float = 2.0):
        self._database = database
        self._bounded = BoundedCall(timeout)

    def collect(self) -> Iterator[GaugeMetricFamily]:
        now = utcnow()
        statement = (
            select(func.count())
            .select_from(event_deliveries)
            .where(
                or_(
                    event_deliveries.c.status == "pending",
                    and_(
                        event_deliveries.c.status == "leased",
                        event_deliveries.c.lease_expires_at < now,
                    ),
                )
            )
        )
        family = GaugeMetricFamily(
            "fabguard_deliveries_pending",
            "Event deliveries waiting to be claimed: status pending, or leased with an "
            "expired lease. Several processes report the same database-wide value; "
            "aggregate with max(), not sum().",
        )

        def count() -> float:
            with self._database.engine.connect() as connection:
                return float(connection.execute(statement).scalar_one())

        try:
            family.add_metric([], self._bounded(count))
        except (SQLAlchemyError, DeadlineExceeded):
            return
        yield family


def _registry(database: Database | None) -> CollectorRegistry:
    registry = CollectorRegistry()
    ProcessCollector(registry=registry)
    if database is not None:
        registry.register(_PendingDeliveries(database))  # type: ignore[arg-type]
    return registry


class ApiMetrics:
    def __init__(self, database: Database | None = None):
        self.registry = _registry(database)
        self.http_requests = Counter(
            "fabguard_http_requests_total",
            "HTTP requests by method, route template and status code.",
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.http_duration = Histogram(
            "fabguard_http_request_duration_seconds",
            "HTTP request latency by method and route template.",
            ["method", "route"],
            registry=self.registry,
        )
        self.events_ingested = Counter(
            "fabguard_events_ingested_total",
            "POST /v1/events outcomes.",
            ["result"],
            registry=self.registry,
        )
        self.approvals = Counter(
            "fabguard_approvals_total",
            "POST /v1/incidents/{incident_id}/approve outcomes.",
            ["result"],
            registry=self.registry,
        )
        for result in EVENT_RESULTS:
            self.events_ingested.labels(result)
        for result in APPROVAL_RESULTS:
            self.approvals.labels(result)


class WorkerMetrics:
    def __init__(self, database: Database | None = None):
        self.registry = _registry(database)
        self.investigations = Counter(
            "fabguard_investigations_total",
            "Investigation attempts by outcome.",
            ["outcome"],
            registry=self.registry,
        )
        self.investigation_duration = Histogram(
            "fabguard_investigation_duration_seconds",
            "Wall time of one investigation attempt (runner call), whatever its outcome.",
            buckets=(0.05, 0.25, 1, 2.5, 5, 10, 20, 30, 60, 90, 120, 180, 300),
            registry=self.registry,
        )
        self.last_poll = Gauge(
            "fabguard_worker_last_poll_timestamp_seconds",
            "Unix time of the last completed poll-loop iteration or graph-node boundary.",
            registry=self.registry,
        )
        self.last_poll.set_to_current_time()
        for outcome in INVESTIGATION_OUTCOMES:
            self.investigations.labels(outcome)


# --------------------------------------------------------------------------- worker HTTP


class Heartbeat:
    """Monotonic "the poll loop is still moving" signal behind the worker's ``/livez``."""

    def __init__(
        self,
        max_age_seconds: float,
        *,
        gauge: Gauge | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_age_seconds = max_age_seconds
        self._gauge = gauge
        self._clock = clock
        self._last = clock()

    def beat(self) -> None:
        self._last = self._clock()
        if self._gauge is not None:
            self._gauge.set_to_current_time()

    @property
    def age_seconds(self) -> float:
        return self._clock() - self._last

    @property
    def alive(self) -> bool:
        return self.age_seconds <= self.max_age_seconds


class _ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


def worker_http_app(registry: CollectorRegistry, heartbeat: Heartbeat) -> Callable[..., Any]:
    """WSGI app: ``/livez`` reports poll-loop progress, every other path serves metrics."""

    metrics_app = make_wsgi_app(registry)

    def app(environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        if environ.get("PATH_INFO") == "/livez":
            alive = heartbeat.alive
            payload: dict[str, Any] = {"status": "alive" if alive else "stalled"}
            if not alive:
                payload["seconds_since_last_poll"] = round(heartbeat.age_seconds, 1)
            body = json.dumps(payload).encode()
            start_response(
                "200 OK" if alive else "503 Service Unavailable",
                [("Content-Type", "application/json"), ("Content-Length", str(len(body)))],
            )
            return [body]
        return metrics_app(environ, start_response)

    return app


def start_worker_http_server(
    port: int, registry: CollectorRegistry, heartbeat: Heartbeat
) -> tuple[WSGIServer, threading.Thread]:
    """Serve ``/metrics`` and ``/livez`` on all interfaces; ``port`` 0 picks a free port."""
    server = make_server(
        "",
        port,
        worker_http_app(registry, heartbeat),
        server_class=_ThreadingWSGIServer,
        handler_class=_QuietHandler,
    )
    thread = threading.Thread(target=server.serve_forever, name="worker-http", daemon=True)
    thread.start()
    return server, thread


# --------------------------------------------------------------------------- HTTP middleware

access_logger = logging.getLogger("fabguard.access")
_QUIET_PATHS = frozenset({METRICS_PATH, "/livez", "/readyz", "/health"})


class RequestContextMiddleware:
    """Request id, access log and HTTP metrics as one pure-ASGI layer.

    Pure ASGI (not ``BaseHTTPMiddleware``) so that unhandled exceptions are counted as
    500 and still carry the request id header.
    """

    def __init__(self, app: ASGIApp, metrics: ApiMetrics):
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        supplied = next(
            (v.decode("latin-1") for k, v in scope["headers"] if k == b"x-request-id"), None
        )
        request_id = resolve_request_id(supplied)
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status_code = 500
        response_started = False

        async def send_with_id(message: Message) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = message["status"]
                headers = [
                    (k, v) for k, v in message.get("headers", []) if k.lower() != b"x-request-id"
                ]
                headers.append((REQUEST_ID_HEADER.lower().encode(), request_id.encode()))
                message = {**message, "headers": headers}
            await send(message)

        try:
            try:
                await self.app(scope, receive, send_with_id)
            except Exception:
                access_logger.exception("unhandled exception")
                if response_started:
                    raise
                status_code = 500
                body = b'{"detail":"internal server error"}'
                await send_with_id(
                    {
                        "type": "http.response.start",
                        "status": 500,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                        ],
                    }
                )
                await send_with_id({"type": "http.response.body", "body": body})
            finally:
                self._record(scope, status_code, time.perf_counter() - started)
        finally:
            request_id_var.reset(token)

    def _record(self, scope: Scope, status_code: int, elapsed: float) -> None:
        route = scope.get("route")
        template = getattr(route, "path", None) or UNMATCHED_ROUTE
        if template == METRICS_PATH:
            return
        method = scope["method"] if scope["method"] in _HTTP_METHODS else "OTHER"
        self.metrics.http_requests.labels(method, template, str(status_code)).inc()
        self.metrics.http_duration.labels(method, template).observe(elapsed)
        fields: dict[str, Any] = {
            "method": method,
            "route": template,
            "status": status_code,
            "duration_ms": round(elapsed * 1000, 2),
        }
        # The peer address. Behind a proxy, uvicorn replaces it with X-Forwarded-For only for
        # peers listed in --forwarded-allow-ips (FORWARDED_ALLOW_IPS), so it cannot be spoofed.
        client = scope.get("client")
        if client:
            fields["client"] = client[0]
        fields.update(scope.get(CALLER_SCOPE_KEY) or {})
        access_logger.log(
            logging.DEBUG if template in _QUIET_PATHS else logging.INFO,
            "request completed",
            extra=fields,
        )

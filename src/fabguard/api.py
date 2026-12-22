"""Narrow FastAPI surface for ingestion, review, and human approval."""

import hmac
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Annotated, Literal, TypeVar

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_PLAIN_0_0_4, generate_latest
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import ConfigurationError, RuntimeSettings, exit_on_configuration_error
from .observability import (
    CALLER_SCOPE_KEY,
    UNMATCHED_ROUTE,
    ApiMetrics,
    BoundedCall,
    DeadlineExceeded,
    RequestContextMiddleware,
    configure_logging,
)
from .resilience import is_connection_error
from .storage import (
    MAX_LIST_LIMIT,
    MAX_LIST_OFFSET,
    ArtifactUnavailable,
    Conflict,
    Database,
    NotFound,
    StaleRevision,
    event_deliveries,
    validate_artifact_id,
    validate_key,
)

logger = logging.getLogger(__name__)

# Every legitimate body is a few hundred bytes of bounded fields; this is generous.
MAX_REQUEST_BODY_BYTES = 64 * 1024


# Placeholder credentials shipped in compose.yaml, the README and the Kubernetes example Secret.
PUBLISHED_TOKEN_PREFIXES = ("insecure-local-", "example-")
MIN_TOKEN_LENGTH = 16
MIN_TOKEN_DISTINCT_CHARACTERS = 8


class _BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """Refuse a request body over ``max_bytes`` before anything parses it.

    Checks the declared Content-Length up front and counts the bytes of a streamed body, so an
    unauthenticated caller cannot make the API buffer an arbitrarily large payload.
    """

    def __init__(self, app: ASGIApp, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        declared = next((v for k, v in scope["headers"] if k == b"content-length"), None)
        if declared is not None and declared.isdigit() and int(declared) > self.max_bytes:
            await self._refuse(send)
            return
        received = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise _BodyTooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if started:
                raise
            await self._refuse(send)

    @staticmethod
    async def _refuse(send: Send) -> None:
        body = b'{"detail":"request body too large"}'
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"connection", b"close"),
        ]
        await send({"type": "http.response.start", "status": 413, "headers": headers})
        await send({"type": "http.response.body", "body": body})


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str]


def _no_nul(value: str) -> str:
    # PostgreSQL text cannot hold NUL. Left to the database it comes back as a 500 that an
    # operator reads as a database fault, when the request was simply invalid.
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


Text = Annotated[str, AfterValidator(_no_nul)]


class PredictionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    score: float = Field(allow_inf_nan=False)
    threshold: float = Field(allow_inf_nan=False)
    decision: Literal["healthy", "abnormal"]
    evaluation_scope: Text = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def consistent_decision(self) -> "PredictionInput":
        expected = "abnormal" if self.score >= self.threshold else "healthy"
        if self.decision != expected:
            raise ValueError("decision must match score >= threshold")
        return self


class EventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evidence_artifact_id: str = Field(min_length=36, max_length=36)
    prediction: PredictionInput
    evidence_version: Text = Field(min_length=1, max_length=100)
    model_version: Text = Field(min_length=1, max_length=100)
    graph_version: Text = Field(min_length=1, max_length=100)
    prompt_version: Text = Field(min_length=1, max_length=100)


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # The column is a PostgreSQL integer: a larger number is an invalid request, not a 500.
    report_revision: int = Field(ge=1, le=2_147_483_647)
    action: Literal["create_internal_ticket"]
    reviewer_id: Text | None = Field(default=None, min_length=1, max_length=100)


def create_app(
    database: Database,
    *,
    api_keys: dict[str, Principal],
    graph_version: str | None = None,
    prompt_version: str | None = None,
    readiness_timeout_seconds: float = 3.0,
    max_body_bytes: int = MAX_REQUEST_BODY_BYTES,
) -> FastAPI:
    """Build an app with explicit dependencies; secrets never have defaults."""
    # No /docs, /redoc or /openapi.json: they are unauthenticated and share the API's port.
    app = FastAPI(
        title="FabGuard API", version="1.0", docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.database = database
    metrics = ApiMetrics(database)
    app.state.metrics = metrics
    # Added first, so it sits inside the access log and a refused body is still logged and counted.
    app.add_middleware(BodyLimitMiddleware, max_bytes=max_body_bytes)
    app.add_middleware(RequestContextMiddleware, metrics=metrics)
    readiness_probe = BoundedCall(readiness_timeout_seconds)

    def get_principal(
        request: Request, authorization: Annotated[str | None, Header()] = None
    ) -> Principal:
        # RFC 7235: the authentication scheme is case-insensitive.
        scheme, _, supplied = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not supplied:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token")
        match = next(
            (
                principal
                for token, principal in api_keys.items()
                if hmac.compare_digest(token.encode(), supplied.encode())
            ),
            None,
        )
        if match is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid bearer token")
        # For the access log: who called, never the credential.
        request.scope[CALLER_SCOPE_KEY] = {
            "subject": match.subject,
            "role": ",".join(sorted(match.roles)),
        }
        return match

    def require(*roles: str):
        def dependency(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
            if not principal.roles.intersection(roles):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "role is not permitted")
            return principal

        return dependency

    # FastAPI's default 422 body echoes each rejected value, and a NaN or Infinity cannot be
    # encoded as JSON, which turned a client error into a 500. Report where and why, not what.
    producer_only = require("producer")
    analyst_only = require("analyst")
    reviewer_only = require("reviewer")

    Model = TypeVar("Model", bound=BaseModel)

    def json_body(model: type[Model], authorize: Callable[..., Principal]) -> Callable[..., object]:
        """Parse the body only after the caller is authenticated and holds the role.

        FastAPI parses a declared body before it runs the dependencies, so an anonymous caller
        got a 422 for malformed JSON and the server parsed whatever it was sent.
        """

        async def dependency(
            request: Request, principal: Annotated[Principal, Depends(authorize)]
        ) -> Model:
            del principal
            try:
                payload = json.loads(await request.body())
            except (ValueError, RecursionError) as exc:  # JSONDecodeError, UnicodeDecodeError
                raise RequestValidationError(
                    [{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]
                ) from exc
            try:
                return model.model_validate(payload)
            except ValidationError as exc:
                raise RequestValidationError(
                    [
                        {**error, "loc": ("body", *error["loc"])}
                        for error in exc.errors(include_url=False, include_input=False)
                    ]
                ) from exc

        return dependency

    def incident_uuid(incident_id: str) -> str:
        try:
            return str(uuid.UUID(incident_id))
        except ValueError as exc:
            raise NotFound("incident not found") from exc

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError):
        detail = [
            {"type": e.get("type"), "loc": list(e.get("loc", ())), "msg": e.get("msg")}
            for e in exc.errors()
        ]
        return JSONResponse(status_code=422, content={"detail": detail})

    @app.exception_handler(NotFound)
    async def not_found(_: Request, exc: NotFound):
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(StaleRevision)
    async def stale(_: Request, exc: StaleRevision):
        return JSONResponse(status_code=409, content={"detail": str(exc), "code": "stale_revision"})

    @app.exception_handler(Conflict)
    async def conflict(_: Request, exc: Conflict):
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ArtifactUnavailable)
    async def artifact_unavailable(_: Request, exc: ArtifactUnavailable):
        logger.error("artifact storage unavailable", extra={"error": str(exc)})
        return JSONResponse(status_code=503, content={"detail": "artifact storage unavailable"})

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError):
        """503 for an outage, 500 for a database that answered with an error.

        A missing table or a revoked grant is not an outage, and neither status tells an
        operator which it was, so the driver's error class and message are logged. The message
        is the server's first line only: statements, parameters and row values stay out.
        """
        cause = getattr(exc, "orig", None) or exc
        outage = is_connection_error(exc)
        logger.error(
            "database error while handling a request",
            extra={
                "error": type(cause).__name__,
                "error_message": (str(cause).splitlines() or [""])[0][:300],
                "route": getattr(request.scope.get("route"), "path", None) or UNMATCHED_ROUTE,
                "outage": outage,
            },
        )
        if outage:
            return JSONResponse(status_code=503, content={"detail": "runtime database unavailable"})
        return JSONResponse(status_code=500, content={"detail": "runtime database error"})

    @app.get("/livez")
    async def livez():
        """Process liveness only: no database, so an outage never restarts the pod."""
        return {"status": "alive"}

    @app.get("/readyz")
    @app.get("/health")
    def readyz():
        """Readiness: the schema must be queryable. ``/health`` is the legacy alias."""

        def check() -> None:
            with database.engine.connect() as connection:
                connection.execute(select(event_deliveries.c.id).limit(1))

        try:
            readiness_probe(check)
        except (SQLAlchemyError, DeadlineExceeded) as exc:
            logger.warning("readiness check failed", extra={"error": type(exc).__name__})
            return JSONResponse(status_code=503, content={"detail": "runtime database unavailable"})
        return {"status": "ready"}

    @app.get("/metrics", include_in_schema=False)
    def prometheus_metrics():
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_PLAIN_0_0_4)

    @app.post("/v1/events", status_code=201)
    def ingest_event(
        body: Annotated[EventInput, Depends(json_body(EventInput, producer_only))],
        response: Response,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ):
        if idempotency_key is None:
            raise HTTPException(400, "Idempotency-Key header is required")
        try:
            validate_key(idempotency_key, name="idempotency key")
            validate_artifact_id(body.evidence_artifact_id)
            # A valid-looking ID is not enough: callers cannot nominate a path
            # or attach an unknown artifact.
            database.resolve_artifact(body.evidence_artifact_id)
            pinned_graph = graph_version or body.graph_version
            pinned_prompt = prompt_version or body.prompt_version
            incident, created = database.ingest_event(
                delivery_key=idempotency_key,
                evidence_artifact_id=body.evidence_artifact_id,
                prediction=body.prediction.model_dump(),
                evidence_version=body.evidence_version,
                model_version=body.model_version,
                graph_version=pinned_graph,
                prompt_version=pinned_prompt,
            )
        except NotFound:
            metrics.events_ingested.labels("not_found").inc()
            raise
        except Conflict:
            metrics.events_ingested.labels("conflict").inc()
            raise
        except ValueError as exc:
            metrics.events_ingested.labels("rejected").inc()
            raise HTTPException(422, str(exc)) from exc
        metrics.events_ingested.labels("created" if created else "duplicate").inc()
        if not created:
            response.status_code = status.HTTP_200_OK
        return {"created": created, "incident": incident}

    @app.get("/v1/incidents")
    def list_incidents(
        _: Annotated[Principal, Depends(require("analyst", "reviewer"))],
        state: Literal["pending", "investigating", "review", "failed"] | None = None,
        limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 50,
        offset: Annotated[int, Query(ge=0, le=MAX_LIST_OFFSET)] = 0,
    ):
        """Find incidents without knowing an ID, for example the ones waiting for review."""
        return {"incidents": database.list_incidents(state=state, limit=limit, offset=offset)}

    @app.get("/v1/incidents/{incident_id}")
    def get_incident(
        incident_id: str, _: Annotated[Principal, Depends(require("analyst", "reviewer"))]
    ):
        return database.get_incident(incident_uuid(incident_id))

    @app.post("/v1/incidents/{incident_id}/investigations", status_code=202)
    def investigate(
        incident_id: str,
        _: Annotated[Principal, Depends(analyst_only)],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ):
        if idempotency_key is None:
            raise HTTPException(400, "Idempotency-Key header is required")
        incident_id = incident_uuid(incident_id)
        try:
            investigation, created = database.request_investigation(
                incident_id,
                request_key=idempotency_key,
                graph_version=graph_version,
                prompt_version=prompt_version,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"created": created, "investigation": investigation}

    @app.post("/v1/incidents/{incident_id}/approve")
    def approve(
        incident_id: str,
        body: Annotated[ApprovalInput, Depends(json_body(ApprovalInput, reviewer_only))],
        principal: Annotated[Principal, Depends(reviewer_only)],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ):
        if idempotency_key is None:
            raise HTTPException(400, "Idempotency-Key header is required")
        incident_id = incident_uuid(incident_id)
        if body.reviewer_id is not None and body.reviewer_id != principal.subject:
            raise HTTPException(403, "reviewer must match authenticated identity")
        try:
            ticket, created = database.approve_ticket(
                incident_id,
                report_revision=body.report_revision,
                reviewer_id=principal.subject,
                action=body.action,
                idempotency_key=idempotency_key,
            )
        except StaleRevision:
            metrics.approvals.labels("stale_revision").inc()
            raise
        except Conflict:
            metrics.approvals.labels("conflict").inc()
            raise
        except NotFound:
            metrics.approvals.labels("not_found").inc()
            raise
        except ValueError as exc:
            metrics.approvals.labels("rejected").inc()
            raise HTTPException(422, str(exc)) from exc
        metrics.approvals.labels("created" if created else "duplicate").inc()
        return {"created": created, "ticket": ticket}

    return app


def _checked_role_tokens(configured: Mapping[str, str | None]) -> dict[str, str]:
    """The role tokens, or a ConfigurationError naming each role that is unusable and why.

    The error never contains a token. The variety rule rejects values such as sixteen of the same
    character; it is a guard against a typo or a lazy placeholder, not an entropy estimate.
    """
    missing = [role for role, token in configured.items() if not token]
    short = [role for role, token in configured.items() if token and len(token) < MIN_TOKEN_LENGTH]
    uniform = [
        role
        for role, token in configured.items()
        if token
        and len(token) >= MIN_TOKEN_LENGTH
        and len(set(token)) < MIN_TOKEN_DISTINCT_CHARACTERS
    ]
    if missing or short or uniform:
        problems = []
        if missing:
            problems.append(f"not set: {', '.join(missing)}")
        if short:
            problems.append(f"shorter than {MIN_TOKEN_LENGTH} characters: {', '.join(short)}")
        if uniform:
            problems.append(
                f"fewer than {MIN_TOKEN_DISTINCT_CHARACTERS} distinct characters: "
                f"{', '.join(uniform)}"
            )
        raise ConfigurationError(
            f"the producer, analyst and reviewer each need their own token of at least "
            f"{MIN_TOKEN_LENGTH} characters with at least {MIN_TOKEN_DISTINCT_CHARACTERS} "
            f"different characters ({'; '.join(problems)}). Generate one with: openssl rand -hex 24"
        )
    return {role: token for role, token in configured.items() if token}


def create_runtime_app() -> FastAPI:
    """Uvicorn factory using environment-only credentials."""

    settings = RuntimeSettings()
    configure_logging(
        settings.log_format,
        settings.log_level,
        secrets=[
            settings.producer_token,
            settings.analyst_token,
            settings.reviewer_token,
            settings.llm_api_key,
        ],
    )
    configured = {
        "producer": settings.producer_token,
        "analyst": settings.analyst_token,
        "reviewer": settings.reviewer_token,
    }
    tokens = _checked_role_tokens(configured)
    if len(set(tokens.values())) != 3:
        raise ConfigurationError("runtime role tokens must be distinct")
    published = sorted(
        role for role, token in tokens.items() if token.lower().startswith(PUBLISHED_TOKEN_PREFIXES)
    )
    if published and not settings.allow_insecure_defaults:
        raise ConfigurationError(
            f"the {', '.join(published)} token(s) are published placeholder values "
            f"(starting {' or '.join(PUBLISHED_TOKEN_PREFIXES)}), so anyone can authenticate with "
            "them. Set real secrets, or set FABGUARD_ALLOW_INSECURE_DEFAULTS=true for a "
            "local-only deployment."
        )
    if published:
        logger.warning(
            "serving with published placeholder tokens (FABGUARD_ALLOW_INSECURE_DEFAULTS is set)",
            extra={"roles": published},
        )
    database = Database(
        settings.require_database_url(),
        artifact_root=settings.artifact_root,
    )
    principals = {
        tokens["producer"]: Principal("replay-producer", frozenset({"producer"})),
        tokens["analyst"]: Principal("local-analyst", frozenset({"analyst"})),
        tokens["reviewer"]: Principal(
            settings.reviewer_subject,
            frozenset({"reviewer"}),
        ),
    }
    return create_app(
        database,
        api_keys=principals,
        graph_version=settings.graph_version,
        prompt_version=settings.prompt_version,
    )


def main() -> None:
    import uvicorn

    # log_config=None leaves logging to configure_logging() in the app factory.
    try:
        uvicorn.run(
            "fabguard.api:create_runtime_app",
            factory=True,
            host="127.0.0.1",
            port=8000,
            log_config=None,
        )
    except ConfigurationError as exc:
        exit_on_configuration_error("fabguard-api", exc)


if __name__ == "__main__":
    main()

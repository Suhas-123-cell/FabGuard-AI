"""Narrow FastAPI surface for ingestion, review, and human approval."""

import hmac
import logging
from dataclasses import dataclass
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_PLAIN_0_0_4, generate_latest
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from .config import RuntimeSettings
from .observability import (
    CALLER_SCOPE_KEY,
    ApiMetrics,
    BoundedCall,
    DeadlineExceeded,
    RequestContextMiddleware,
    configure_logging,
)
from .storage import (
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


# Placeholder credentials shipped in compose.yaml, the README and the Kubernetes example Secret.
PUBLISHED_TOKEN_PREFIXES = ("insecure-local-", "example-")


@dataclass(frozen=True)
class Principal:
    subject: str
    roles: frozenset[str]


class PredictionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    score: float = Field(allow_inf_nan=False)
    threshold: float = Field(allow_inf_nan=False)
    decision: Literal["healthy", "abnormal"]
    evaluation_scope: str = Field(min_length=1, max_length=200)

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
    evidence_version: str = Field(min_length=1, max_length=100)
    model_version: str = Field(min_length=1, max_length=100)
    graph_version: str = Field(min_length=1, max_length=100)
    prompt_version: str = Field(min_length=1, max_length=100)


class ApprovalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    report_revision: int = Field(ge=1)
    action: Literal["create_internal_ticket"]
    reviewer_id: str | None = Field(default=None, min_length=1, max_length=100)


def create_app(
    database: Database,
    *,
    api_keys: dict[str, Principal],
    graph_version: str | None = None,
    prompt_version: str | None = None,
    readiness_timeout_seconds: float = 3.0,
) -> FastAPI:
    """Build an app with explicit dependencies; secrets never have defaults."""
    # No /docs, /redoc or /openapi.json: they are unauthenticated and share the API's port.
    app = FastAPI(
        title="FabGuard API", version="1.0", docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.database = database
    metrics = ApiMetrics(database)
    app.state.metrics = metrics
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
    async def database_unavailable(_: Request, exc: SQLAlchemyError):
        return JSONResponse(status_code=503, content={"detail": "runtime database unavailable"})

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
        body: EventInput,
        response: Response,
        principal: Annotated[Principal, Depends(require("producer"))],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ):
        del principal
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

    @app.get("/v1/incidents/{incident_id}")
    def get_incident(
        incident_id: str, _: Annotated[Principal, Depends(require("analyst", "reviewer"))]
    ):
        try:
            return database.get_incident(incident_id)
        except ValueError as exc:
            raise HTTPException(404, "incident not found") from exc

    @app.post("/v1/incidents/{incident_id}/investigations", status_code=202)
    def investigate(
        incident_id: str,
        _: Annotated[Principal, Depends(require("analyst"))],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ):
        if idempotency_key is None:
            raise HTTPException(400, "Idempotency-Key header is required")
        try:
            investigation, created = database.request_investigation(
                incident_id, request_key=idempotency_key
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return {"created": created, "investigation": investigation}

    @app.post("/v1/incidents/{incident_id}/approve")
    def approve(
        incident_id: str,
        body: ApprovalInput,
        principal: Annotated[Principal, Depends(require("reviewer"))],
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ):
        if idempotency_key is None:
            raise HTTPException(400, "Idempotency-Key header is required")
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
    tokens = {
        "producer": settings.producer_token,
        "analyst": settings.analyst_token,
        "reviewer": settings.reviewer_token,
    }
    if any(not token or len(token) < 16 for token in tokens.values()):
        raise RuntimeError("distinct producer, analyst, and reviewer tokens are required")
    if len(set(tokens.values())) != 3:
        raise RuntimeError("runtime role tokens must be distinct")
    published = sorted(
        role for role, token in tokens.items() if token.lower().startswith(PUBLISHED_TOKEN_PREFIXES)
    )
    if published and not settings.allow_insecure_defaults:
        raise RuntimeError(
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
        settings.database_url,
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
    uvicorn.run(
        "fabguard.api:create_runtime_app",
        factory=True,
        host="127.0.0.1",
        port=8000,
        log_config=None,
    )


if __name__ == "__main__":
    main()

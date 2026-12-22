"""Runtime and experiment configuration with safe local defaults."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Literal, NoReturn

from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class ConfigurationError(RuntimeError):
    """A setting an operator must fix; entry points report it in one line, without a traceback."""


def exit_on_configuration_error(program: str, exc: ConfigurationError) -> NoReturn:
    """One line on stderr and exit code 2, the way every entry point reports a bad setting."""
    print(f"{program}: configuration error: {exc}", file=sys.stderr, flush=True)
    raise SystemExit(2) from None


def load_runtime_settings(program: str) -> RuntimeSettings:
    """The runtime settings, or a one-line report and exit code 2 if a value is invalid."""
    try:
        return RuntimeSettings()
    except ConfigurationError as exc:
        exit_on_configuration_error(program, exc)


DATABASE_URL_SCHEMES = ("postgresql://", "postgresql+psycopg://")


def database_url_problem(url: str) -> str | None:
    """Why this is not a usable PostgreSQL URL, in words that never quote any part of it.

    The drivers' own messages repeat the URL, or pieces of it, password included, so every
    mistake they would report is caught here first.
    """
    if not url.startswith(DATABASE_URL_SCHEMES):
        return f"must start with {' or '.join(DATABASE_URL_SCHEMES)}, without quotes"
    if any(character.isspace() for character in url):
        return "must not contain spaces; percent-encode one in the password as %20"
    after_host = url.split("://", 1)[1].partition("/")[2].partition("?")[0]
    if "@" in after_host:
        # In "u:12/x@h" SQLAlchemy reads the password "12/x" and libpq the host "u", port "12".
        return "has an '@' after a '/'; percent-encode '/' in the password as %2F and '@' as %40"
    try:
        make_url(url)  # SQLAlchemy's reading, then libpq's: the runtime uses both
        parts = conninfo_to_dict("postgresql://" + url.split("://", 1)[1])
    except (ArgumentError, ValueError, ProgrammingError):
        return "does not parse; check the port and percent-encode special characters"
    host = str(parts.get("host") or parts.get("hostaddr") or "")
    if not host:
        return "names no host"
    if "@" in host:
        return "has an '@' in its host; percent-encode one in the password as %40"
    ports = str(parts.get("port") or "")
    if ports and not all(p.isdigit() and 0 < int(p) <= 65535 for p in ports.split(",")):
        return "has a port that is not a number from 1 to 65535"
    return None


class FeatureConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    sample_rate_hz: int = 42_000
    window_seconds: float = 1.0
    hop_seconds: float = 0.5
    band_edges_hz: tuple[tuple[float, float], ...] = (
        (0.0, 500.0),
        (500.0, 2_000.0),
        (2_000.0, 5_000.0),
        (5_000.0, 10_000.0),
        (10_000.0, 21_000.0),
    )


class EvaluationConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    seed: int = 17
    primary_bearings: tuple[int, ...] = (*range(1, 11), *range(16, 21))
    quarantined_bearings: tuple[int, ...] = tuple(range(11, 16))
    threshold_quantiles: tuple[float, ...] = (0.95, 0.975, 0.99)
    isolation_forest_estimators: tuple[int, ...] = (100, 250)
    isolation_forest_contamination: tuple[float, ...] = (0.01, 0.025, 0.05)
    random_forest_estimators: tuple[int, ...] = (150, 300)
    random_forest_max_depth: tuple[int, ...] = (4, 8)
    inner_folds: int = 4


class ExperimentConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    dataset_version: str = "UORED-VAFCLS-v5"
    task: Literal["healthy_vs_abnormal"] = "healthy_vs_abnormal"
    feature: FeatureConfig = Field(default_factory=FeatureConfig)
    evaluation: EvaluationConfig = Field(default_factory=EvaluationConfig)

    @classmethod
    def from_json(cls, path: str | Path) -> ExperimentConfig:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))

    def write_json(self, path: str | Path) -> None:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(self.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


class RuntimeSettings(BaseSettings):
    """Environment-only secrets and service locations.

    Secrets are deliberately excluded from serialized run configuration.
    """

    model_config = SettingsConfigDict(
        env_prefix="FABGUARD_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # No default: a process that reads the database URL must be given one. A built-in URL would
    # connect as the owner with a published password and bypass the per-service database roles.
    # Read it through `require_database_url()`, which names the variable when it is missing.
    database_url: str | None = None
    checkpoint_database_url: str | None = None
    artifact_root: Path = Path("runs/replays")
    api_url: str = "http://127.0.0.1:8000"
    manifest: Path = Path("manifests/uored_vafcls_v5.json")
    model: Path = Path("runs/uored-v5-seed17/model.joblib")
    # The model is a pickle. Pin its sha256 here (not beside the file) so that someone who can
    # write the model's directory cannot also change what is accepted. Unset, the .sha256 sidecar
    # guards against corruption only.
    model_sha256: str | None = None
    embedder: Literal["hash", "bge"] = "hash"
    # How the worker ranks reference passages. `auto` picks full-text (any term) with the `hash`
    # embedder and hybrid (full-text + vector, fused) with `bge`: see docs/RETRIEVAL.md for the
    # measurements behind that choice. Any other value is used as written, whatever the embedder.
    retrieval_mode: Literal["auto", "hybrid", "fts", "fts_and", "vector"] = "auto"
    llm_provider: Literal["offline", "groq", "openai_compatible"] = "groq"
    llm_model: str = "openai/gpt-oss-20b"
    llm_base_url: str = "https://api.groq.com/openai/v1"
    llm_api_key: str | None = None
    run_deadline_seconds: int = Field(default=120, ge=1)
    llm_timeout_seconds: int = Field(default=25, ge=1)
    trace_nodes: bool = False
    audio_enabled: bool = True
    graph_version: str = "fabguard-graph-v1"
    prompt_version: str = "fabguard-report-v1"
    # The API refuses to start with the published placeholder tokens (insecure-local-*,
    # example-*) unless this is true. Compose and the local Kubernetes overlay set it.
    allow_insecure_defaults: bool = False
    producer_token: str | None = None
    analyst_token: str | None = None
    reviewer_token: str | None = None
    # The Streamlit UI has no login. Only when this is true does it load the reviewer token and
    # offer an Approve button, so enable it for a local demo bound to 127.0.0.1 and nowhere else.
    ui_allow_approve: bool = False
    reviewer_subject: str = Field(default="local-reviewer", min_length=1, max_length=100)
    log_format: Literal["json", "text"] = "text"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # 0 disables the worker's Prometheus endpoint (compose, Kubernetes and AWS set 9100).
    worker_metrics_port: int = Field(default=0, ge=0, le=65535)
    # After SIGTERM/SIGINT an in-flight investigation may keep running for this long; at the
    # next graph-node boundary after it elapses the delivery is released (not failed).
    worker_shutdown_grace_seconds: int = Field(default=20, ge=0)

    def __init__(self, **values: Any) -> None:
        # A mistyped value would otherwise end the program in a pydantic traceback. Name each
        # variable and what it accepts, never the value: it may be a secret in the wrong place.
        try:
            super().__init__(**values)
        except ValidationError as exc:
            problems = [
                f"FABGUARD_{str(error['loc'][0]).upper()}: {error['msg']}"
                if error["loc"]
                else str(error["msg"])
                for error in exc.errors(include_input=False)
            ]
            raise ConfigurationError(
                "invalid value in the environment or .env: " + "; ".join(problems)
            ) from None

    @field_validator("model_sha256", mode="before")
    @classmethod
    def _empty_model_pin_is_unset(cls, value: object) -> object:
        # `FABGUARD_MODEL_SHA256=` in .env means "no pin", not a pin of the empty string.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("llm_api_key")
    @classmethod
    def _trimmed_api_key(cls, value: str | None) -> str | None:
        # Trimmed here too, so the log redactor is given the key as it is sent.
        return (value or "").strip() or None

    @field_validator("database_url", "checkpoint_database_url")
    @classmethod
    def _usable_database_url(cls, value: str | None) -> str | None:
        url = (value or "").strip()
        if not url:
            return None
        problem = database_url_problem(url)
        if problem:
            raise ValueError(problem)
        return url

    @field_validator("log_format", mode="before")
    @classmethod
    def _lower_log_format(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    def require_database_url(self) -> str:
        """The runtime database URL, or a ConfigurationError that names FABGUARD_DATABASE_URL."""
        if not self.database_url:
            raise ConfigurationError(
                "FABGUARD_DATABASE_URL is not set. Set it to this service's PostgreSQL URL, for "
                "example postgresql+psycopg://<role>:<password>@<host>:5432/fabguard (see "
                ".env.example)."
            )
        return self.database_url

    @property
    def checkpoint_url(self) -> str:
        url = self.checkpoint_database_url or self.require_database_url()
        return url.replace("postgresql+psycopg://", "postgresql://", 1)


DEFAULT_EXPERIMENT_CONFIG = ExperimentConfig()

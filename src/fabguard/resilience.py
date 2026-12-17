"""Classify failures as infrastructure outages or domain failures.

An infrastructure failure (database connection lost, provider unreachable, a schema or grant
that does not match this build) says nothing about the incident, so the delivery must be retried
later without spending an attempt. A domain
failure (invalid model output, no applicable reference passage) is the answer for this
revision and is reported to the reviewer as insufficient evidence.
"""

from __future__ import annotations

import psycopg
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from .llm import ProviderConfigurationError, TransientLLMError

_CONNECTION_ERRORS = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
    OperationalError,
    InterfaceError,
    # Every pooled connection stayed busy for ``pool_timeout``. The database may be healthy, but
    # this process could not reach it, and the same request can succeed a moment later.
    PoolTimeoutError,
)


# The database answered, but the deployment is wrong: a migration has not run or a role is
# missing a grant. Every incident would fail the same way, so this is not the incident's answer.
_SCHEMA_ERRORS = (
    psycopg.errors.InsufficientPrivilege,
    psycopg.errors.UndefinedTable,
    psycopg.errors.UndefinedColumn,
)

_INFRASTRUCTURE_ERRORS = (TransientLLMError, ProviderConfigurationError, *_CONNECTION_ERRORS)


def is_configuration_error(exc: BaseException) -> bool:
    """True when the deployment is misconfigured and only an operator can fix it.

    That is a provider that rejects our credentials or model, or a database whose schema or
    grants do not match this build. Retrying soon cannot help, so callers wait longer.
    """
    if isinstance(exc, (ProviderConfigurationError, *_SCHEMA_ERRORS)):
        return True
    # SQLAlchemy wraps the driver's error and keeps it as ``orig``.
    return isinstance(exc, DBAPIError) and isinstance(exc.orig, _SCHEMA_ERRORS)


def is_connection_error(exc: BaseException) -> bool:
    """True when the database could not be reached or the connection was lost."""
    if isinstance(exc, _CONNECTION_ERRORS):
        return True
    # A DBAPI error raised while the connection was being invalidated.
    return isinstance(exc, DBAPIError) and bool(exc.connection_invalidated)


def is_infrastructure_error(exc: BaseException) -> bool:
    """True for failures that are not the incident's: outages and misconfiguration.

    That is a connection-class database error, a transient provider failure, or anything
    ``is_configuration_error`` accepts: the same failure would hit every incident.
    """
    return (
        isinstance(exc, _INFRASTRUCTURE_ERRORS)
        or is_configuration_error(exc)
        or is_connection_error(exc)
    )

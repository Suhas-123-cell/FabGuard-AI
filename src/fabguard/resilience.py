"""Classify failures as infrastructure outages or domain failures.

An infrastructure failure (database connection lost, provider unreachable) says nothing about
the incident, so the delivery must be retried later without spending an attempt. A domain
failure (invalid model output, no applicable reference passage) is the answer for this
revision and is reported to the reviewer as insufficient evidence.
"""

from __future__ import annotations

import psycopg
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from .llm import ProviderConfigurationError, TransientLLMError

_CONNECTION_ERRORS = (
    psycopg.OperationalError,
    psycopg.InterfaceError,
    OperationalError,
    InterfaceError,
)


_INFRASTRUCTURE_ERRORS = (TransientLLMError, ProviderConfigurationError, *_CONNECTION_ERRORS)


def is_infrastructure_error(exc: BaseException) -> bool:
    """True for connection-class database errors and provider errors that are not the incident's.

    That is a transient provider failure, or a provider that rejects our credentials or model
    (``ProviderConfigurationError``): the same failure would hit every incident.
    """
    if isinstance(exc, _INFRASTRUCTURE_ERRORS):
        return True
    # A DBAPI error raised while the connection was being invalidated.
    return isinstance(exc, DBAPIError) and bool(exc.connection_invalidated)

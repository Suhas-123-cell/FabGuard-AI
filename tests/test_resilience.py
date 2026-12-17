from __future__ import annotations

import psycopg
import pytest
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.exc import TimeoutError as PoolTimeout

from fabguard.llm import ProviderConfigurationError, TransientLLMError
from fabguard.resilience import (
    is_configuration_error,
    is_connection_error,
    is_infrastructure_error,
)


def _wrapped(kind, driver_error):
    return kind("SELECT 1", {}, driver_error)


@pytest.mark.parametrize(
    "error",
    [
        psycopg.OperationalError("connection refused"),
        _wrapped(OperationalError, psycopg.OperationalError("server closed the connection")),
        PoolTimeout("QueuePool limit of size 5 overflow 10 reached, connection timed out"),
    ],
)
def test_an_unreachable_or_saturated_database_is_an_outage(error):
    assert is_connection_error(error)
    assert is_infrastructure_error(error)
    assert not is_configuration_error(error)


@pytest.mark.parametrize(
    "driver_error",
    [
        psycopg.errors.InsufficientPrivilege("permission denied for table incidents"),
        psycopg.errors.UndefinedTable('relation "incidents" does not exist'),
        psycopg.errors.UndefinedColumn('column "infrastructure_releases" does not exist'),
    ],
)
def test_a_missing_grant_or_migration_is_configuration_not_an_outage(driver_error):
    error = _wrapped(ProgrammingError, driver_error)
    assert is_configuration_error(error) and is_configuration_error(driver_error)
    assert is_infrastructure_error(error)
    assert not is_connection_error(error)


def test_provider_failures_are_infrastructure_and_only_rejections_are_configuration():
    assert is_infrastructure_error(TransientLLMError("timeout"))
    assert not is_configuration_error(TransientLLMError("timeout"))
    assert is_configuration_error(ProviderConfigurationError("401"))


@pytest.mark.parametrize(
    "error",
    [
        ValueError("invalid model output"),
        _wrapped(IntegrityError, psycopg.errors.UniqueViolation("duplicate key")),
        TimeoutError("an operating-system timeout, not the pool's"),
    ],
)
def test_a_domain_failure_is_not_infrastructure(error):
    assert not is_infrastructure_error(error)
    assert not is_connection_error(error)

from __future__ import annotations

from pathlib import Path

import pytest

from agentflow_core.config.tenant_database import TenantDatabaseRegistrySettings
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.connection_budget import (
    check_connection_ceiling,
    connection_footprint,
    replace_deployment_table,
)

_ROOT = Path(__file__).resolve().parents[3]


def _config(pool_size: int, max_overflow: int) -> DatabaseConfig:
    return DatabaseConfig(
        database_type="postgresql",
        connection_string="postgresql+asyncpg://x",
        pool_size=pool_size,
        max_overflow=max_overflow,
    )


def test_registry_on_caps_checkouts_at_the_process_limit():
    registry = TenantDatabaseRegistrySettings(MAX_TENANT_DATABASE_INSTANCES=200, DB_PROCESS_ADMISSION_LIMIT=50)
    footprint = connection_footprint(_config(1, 10), registry)
    assert (footprint.held_idle, footprint.checked_out, footprint.total) == (200, 50, 251)


def test_registry_off_has_no_process_ceiling():
    registry = TenantDatabaseRegistrySettings(DB_TENANT_REGISTRY_ENABLED=False, MAX_TENANT_DATABASE_INSTANCES=200)
    assert connection_footprint(_config(1, 10), registry).total == 200 * 11 + 1


def test_small_pools_never_exceed_their_physical_capacity():
    registry = TenantDatabaseRegistrySettings(MAX_TENANT_DATABASE_INSTANCES=2, DB_PROCESS_ADMISSION_LIMIT=50)
    assert connection_footprint(_config(1, 2), registry).total == 2 * 3 + 1


def test_declared_ceiling_fails_startup_only_when_exceeded():
    footprint = connection_footprint(_config(1, 10), TenantDatabaseRegistrySettings())
    check_connection_ceiling(footprint, None)
    check_connection_ceiling(footprint, footprint.total)
    with pytest.raises(RuntimeError, match="DB_MAX_CONNECTIONS_PER_PROCESS"):
        check_connection_ceiling(footprint, footprint.total - 1)


def test_deployment_doc_table_matches_the_function():
    document = (_ROOT / "docs" / "deployment.md").read_text()
    assert replace_deployment_table(document) == document, (
        "docs/deployment.md connection table is stale; regenerate it with "
        "`python -m framework.database.connection_budget`"
    )

from __future__ import annotations

import asyncio
import os
import time

import pytest
from sqlalchemy import text
from sqlalchemy.engine.url import make_url

from framework.database.base import DatabaseConfig
from framework.database.errors import DatabaseBusyError
from framework.database.postgresql import PostgreSQLDatabase
from framework.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL not set"),
]


def _postgres_registry() -> tuple[TenantDatabaseRegistry, list[PostgreSQLDatabase]]:
    databases: list[PostgreSQLDatabase] = []
    database_url = make_url(os.environ["DATABASE_URL"])
    if database_url.drivername in {"postgres", "postgresql"}:
        database_url = database_url.set(drivername="postgresql+asyncpg")

    def create_database(tenant_name: str) -> PostgreSQLDatabase:  # noqa: ARG001
        database = PostgreSQLDatabase(
            DatabaseConfig(
                database_type="postgresql",
                connection_string=database_url.render_as_string(hide_password=False),
                pool_size=1,
                max_overflow=0,
                pool_timeout=30,
            )
        )
        databases.append(database)
        return database

    settings = TenantDatabaseRegistrySettings(
        enabled=True,
        tenant_admission_limit=1,
        process_admission_limit=1,
        admission_timeout_seconds=0.05,
        retry_after_seconds=1,
        idle_eviction_enabled=True,
        idle_ttl_seconds=0.01,
        sweep_interval_seconds=60,
        shutdown_timeout_seconds=1,
    )
    return TenantDatabaseRegistry(create_database=create_database, max_instances=2, settings=settings), databases


@pytest.mark.asyncio
async def test_postgres_checkout_blocks_eviction_saturates_quickly_and_recreates() -> None:
    registry, databases = _postgres_registry()
    database = await registry.get_or_create("postgres-test")
    entry = registry._entries["postgres-test"]
    release = asyncio.Event()
    checked_out = asyncio.Event()

    async def hold_connection() -> None:
        async with database.async_session_factory() as session:
            await session.execute(text("SELECT 1"))
            checked_out.set()
            await release.wait()

    holder = asyncio.create_task(hold_connection())
    await checked_out.wait()
    entry.last_used_at = 0
    assert entry.checked_out == 1
    assert await registry.evict_idle() == 0

    started = time.monotonic()
    with pytest.raises(DatabaseBusyError):
        async with database.async_session_factory():
            pass
    assert time.monotonic() - started < 0.2

    release.set()
    await holder
    entry.last_used_at = 0
    assert await registry.evict_idle() == 1
    replacement = await registry.get_or_create("postgres-test")
    assert replacement is not database
    assert len(databases) == 2
    await registry.shutdown()

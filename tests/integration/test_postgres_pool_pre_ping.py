"""A reused PostgreSQL connection needs one checkout probe and still recovers if stale."""

import asyncio
import os

import pytest
from sqlalchemy import text

from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_pool_probes_reused_connection_once_and_replaces_stale_socket():
    db = PostgreSQLSessionPool(
        DatabaseConfig(
            database_type="postgresql",
            connection_string=os.environ["DATABASE_URL"],
            pool_size=1,
            max_overflow=0,
            pool_pre_ping=True,
            pgbouncer_mode=True,
        )
    )
    await db.initialize()
    try:
        assert db.engine is not None
        async with db.engine.connect() as conn:
            driver = (await conn.get_raw_connection()).driver_connection
            assert driver is not None

        queries = []
        with driver.query_logger(queries.append):
            async with db.engine.connect() as conn:
                assert (await conn.get_raw_connection()).driver_connection is driver
                assert not driver.is_in_transaction()
            await asyncio.sleep(0)  # asyncpg schedules query log callbacks on the loop
        assert [query.query for query in queries] == ["SELECT 1"]

        driver.terminate()
        async with db.engine.connect() as conn:
            assert (await conn.get_raw_connection()).driver_connection is not driver
            assert await conn.scalar(text("SELECT 42")) == 42
    finally:
        await db.close()

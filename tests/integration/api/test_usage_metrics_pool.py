"""Usage cancellation must return real PostgreSQL connections to their pool."""

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace
from typing import cast
import uuid

from fastapi import HTTPException
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection

import agentflow_core.app.endpoints.usage as usage_endpoint
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.tenant_registry import TenantDatabaseRegistry, TenantDatabaseRegistrySettings


@pytest.mark.parametrize("stop", ["deadline", "cancel"])
async def test_stopped_usage_batch_cancels_postgres_waits_and_returns_pool_connections(
    requires_database: str, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    db = PostgreSQLSessionPool(
        DatabaseConfig(
            database_type="postgresql",
            connection_string=requires_database,
            pool_size=3,
            max_overflow=0,
        )
    )
    await db.initialize()
    assert db.engine is not None
    # Two-int advisory keys isolate this test from every other DB user. The
    # blocker uses one connection; Usage has two remaining and cannot rely
    # on overflow to recover from a leaked connection.
    lock_key = uuid.uuid4().int & 0x7FFFFFFF
    params = {"namespace": 172934, "key": lock_key}
    lock_sql = sa.text("SELECT pg_advisory_xact_lock(:namespace, :key)")
    waiting_sql = sa.text(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
        "AND classid = :namespace AND objid = :key AND NOT granted"
    )

    async def wait_for_blocked_queries(observer: AsyncConnection) -> None:
        while (await observer.execute(waiting_sql, params)).scalar_one() != 2:
            # Each real database round trip yields to the Usage tasks.
            pass

    deadline = asyncio.timeout(None)
    monkeypatch.setattr(
        usage_endpoint, "asyncio", SimpleNamespace(**(vars(asyncio) | {"timeout": lambda _seconds: deadline}))
    )
    try:
        async with db.engine.connect() as blocker:
            await blocker.execute(lock_sql, params)
            batch = asyncio.create_task(
                usage_endpoint._execute_usage_metric_query_batch(
                    db,
                    [(f"metric_{index}", lock_sql, params, "one") for index in range(28)],
                )
            )
            try:
                await asyncio.wait_for(wait_for_blocked_queries(blocker), timeout=5)
                if stop == "deadline":
                    deadline.reschedule(0)
                    with pytest.raises(HTTPException) as raised:
                        await asyncio.wait_for(batch, timeout=5)
                    assert raised.value.status_code == 504
                else:
                    batch.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(batch, timeout=5)

                assert (await blocker.execute(waiting_sql, params)).scalar_one() == 0
                # Check out both released slots concurrently, while the
                # blocker still owns the fifth. A leaked session fails here.
                async with AsyncExitStack() as sessions:
                    for _ in range(2):
                        session = await sessions.enter_async_context(db.async_session_factory())
                        result = await asyncio.wait_for(session.execute(sa.text("SELECT 1")), timeout=5)
                        assert result.scalar_one() == 1
            finally:
                batch.cancel()
                await asyncio.gather(batch, return_exceptions=True)
                await blocker.rollback()
    finally:
        await db.close()


def _tenant_registry(
    database_url: str, monkeypatch: pytest.MonkeyPatch, *, managed: bool
) -> tuple[TenantDatabaseRegistry, list[int]]:
    """A registry with the documented defaults: 12 leases per tenant, 1 s admission wait."""
    monkeypatch.setenv("DB_POOL_SIZE", "5")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "10")
    checkouts: list[int] = []

    def create_database(_tenant_name: str) -> PostgreSQLSessionPool:
        return PostgreSQLSessionPool(
            DatabaseConfig(database_type="postgresql", connection_string=database_url, pool_size=5, max_overflow=10)
        )

    registry = TenantDatabaseRegistry(
        create_database=create_database,
        max_instances=1,
        settings=TenantDatabaseRegistrySettings(
            enabled=managed,
            tenant_admission_limit=12,
            process_admission_limit=50,
            admission_timeout_seconds=1.0,
        ),
    )
    return registry, checkouts


def _count_statements_per_checkout(db: PostgreSQLSessionPool, checkouts: list[int]) -> None:
    assert db.engine is not None

    def checkout(_conn: object, record: object, _proxy: object) -> None:
        record.info["usage_test_lease"] = len(checkouts)  # type: ignore[attr-defined]
        checkouts.append(0)

    def statement(conn: sa.Connection, *_args: object) -> None:
        checkouts[conn.info["usage_test_lease"]] += 1

    sa.event.listen(db.engine.sync_engine, "checkout", checkout)
    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", statement)


@pytest.mark.parametrize("managed", [True, False], ids=["managed_registry", "plain_pool"])
async def test_usage_report_holds_a_managed_lease_for_one_query_and_a_pool_session_for_two(
    requires_database: str, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    registry, checkouts = _tenant_registry(requires_database, monkeypatch, managed=managed)
    db = cast(PostgreSQLSessionPool, await registry.get_or_create("usage-leases"))
    try:
        _count_statements_per_checkout(db, checkouts)
        rows = await usage_endpoint._execute_usage_metric_query_batch(
            db,
            [
                (f"metric_{index}", sa.text("SELECT CAST(:index AS integer) AS value"), {"index": index}, "one")
                for index in range(28)
            ],
        )
    finally:
        await registry.shutdown()

    assert {name: row["value"] for name, row in rows.items()} == {f"metric_{index}": index for index in range(28)}
    assert sum(checkouts) == 28
    if managed:
        # One query per lease, as before queries shared a session: 28 checkouts.
        assert checkouts == [1] * 28
    else:
        assert checkouts == [2] * 14

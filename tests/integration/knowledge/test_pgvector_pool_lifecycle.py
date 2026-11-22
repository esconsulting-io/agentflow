"""A KB detaches; the application owns shared pool draining and termination."""

import asyncio
import os

import pytest

from framework.knowledge.vectordb.pgvector_db import PGVectorDB, close_shared_pools

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("stuck", [False, True])
async def test_shared_vector_pool_is_reused_then_drained_or_terminated(stuck):
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    first, second = PGVectorDB(dsn=dsn, kb_id="pool-lifecycle"), PGVectorDB(dsn=dsn, kb_id="pool-lifecycle")
    try:
        await first._ensure_pool()
        await second._ensure_pool()
        pool = first._pool
        assert pool is second._pool
        await first.close()
        async with pool.acquire() as connection:
            assert await connection.fetchval("SELECT 1") == 1

        lease = await pool.acquire()
        raw_connection = lease._con
        shutdown = asyncio.create_task(close_shared_pools(timeout_seconds=0.05 if stuck else 2))
        await asyncio.sleep(0)
        assert not shutdown.done()
        if stuck:
            with pytest.raises(TimeoutError):
                await shutdown
            assert raw_connection.is_closed()
        else:
            await pool.release(lease)
            await shutdown
        assert pool.is_closing()
        await second._ensure_pool()
        assert second._pool is not pool
        async with second._pool.acquire() as connection:
            assert await connection.fetchval("SELECT 1") == 1
    finally:
        await close_shared_pools()


@pytest.mark.parametrize("close_own_pool", [True, False])
def test_pool_left_by_a_closed_event_loop_is_replaced(close_own_pool):
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    pools = []

    async def use_pool(*, last: bool) -> int:
        db = PGVectorDB(dsn=dsn, kb_id="pool-lifecycle")
        await db._ensure_pool()
        pools.append(db._pool)
        try:
            async with db._pool.acquire() as connection:
                return await connection.fetchval("SELECT 1")
        finally:
            if last:
                await close_shared_pools()
            elif close_own_pool:
                # Callers that predate close_shared_pools close the pool they were handed.
                await db._pool.close()

    assert asyncio.run(use_pool(last=False)) == 1
    assert asyncio.run(use_pool(last=False)) == 1
    assert asyncio.run(use_pool(last=True)) == 1
    assert len({id(pool) for pool in pools}) == 3


async def test_pool_owned_by_a_live_foreign_loop_is_not_replaced():
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    db = PGVectorDB(dsn=dsn, kb_id="pool-lifecycle")
    try:
        await db._ensure_pool()
        with pytest.raises(RuntimeError, match="another event loop"):
            await asyncio.to_thread(asyncio.run, PGVectorDB(dsn=dsn, kb_id="pool-lifecycle")._ensure_pool())
    finally:
        await close_shared_pools()

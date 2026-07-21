from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.engine.url import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from framework.services.execution_guard import acquire_locks

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL not set"),
]


def _async_database_url() -> str:
    database_url = make_url(os.environ["DATABASE_URL"])
    if database_url.drivername in {"postgres", "postgresql"}:
        database_url = database_url.set(drivername="postgresql+asyncpg")
    return database_url.render_as_string(hide_password=False)


async def _wait_until_advisory_lock_waits(session: AsyncSession, backend_pids: set[int]) -> None:
    for _ in range(100):
        result = await session.execute(
            text(
                """
                SELECT pid
                FROM pg_stat_activity
                WHERE pid = ANY(CAST(:backend_pids AS integer[]))
                  AND wait_event_type = 'Lock'
                  AND wait_event = 'advisory'
                """
            ),
            {"backend_pids": list(backend_pids)},
        )
        if set(result.scalars()) == backend_pids:
            return
        await asyncio.sleep(0.01)
    pytest.fail("contending sessions did not wait for the advisory lock")


@pytest.mark.asyncio
async def test_reversed_lock_sets_wait_in_order_and_complete_without_deadlock() -> None:
    engine = create_async_engine(_async_database_url())
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex
    lower_key = f"execution-guard:{suffix}:a"
    higher_key = f"execution-guard:{suffix}:z"
    backend_pids: asyncio.Queue[int] = asyncio.Queue()
    contenders: list[asyncio.Task[None]] = []

    async def acquire_reversed(keys: list[str]) -> None:
        async with session_factory() as session, session.begin():
            pid = await session.scalar(text("SELECT pg_backend_pid()"))
            assert pid is not None
            await backend_pids.put(pid)
            await acquire_locks(session, keys)

    try:
        async with session_factory() as blocker:
            async with blocker.begin():
                await acquire_locks(blocker, [lower_key])
                contenders = [
                    asyncio.create_task(acquire_reversed([higher_key, lower_key])),
                    asyncio.create_task(acquire_reversed([lower_key, higher_key])),
                ]
                pids = {await backend_pids.get(), await backend_pids.get()}

                async with session_factory() as observer, observer.begin():
                    await _wait_until_advisory_lock_waits(observer, pids)
                    higher_lock_is_free = await observer.scalar(
                        text("SELECT pg_try_advisory_xact_lock(hashtext(:lock_key))"),
                        {"lock_key": higher_key},
                    )
                    assert higher_lock_is_free is True

            await asyncio.wait_for(asyncio.gather(*contenders), timeout=5)

        async with session_factory() as verifier, verifier.begin():
            locks_released = await verifier.scalar(
                text(
                    """
                    SELECT bool_and(pg_try_advisory_xact_lock(hashtext(lock_key)))
                    FROM unnest(CAST(:lock_keys AS text[])) AS lock_keys(lock_key)
                    """
                ),
                {"lock_keys": [lower_key, higher_key]},
            )
            assert locks_released is True
    finally:
        for contender in contenders:
            if not contender.done():
                contender.cancel()
        await asyncio.gather(*contenders, return_exceptions=True)
        await engine.dispose()

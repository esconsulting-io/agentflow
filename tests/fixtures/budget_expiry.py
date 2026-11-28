import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool


@asynccontextmanager
async def paused_expiry_snapshot(sessions, database):
    key = uuid4().int % (2**31)
    blocker = create_async_engine(database.url, poolclass=NullPool)
    started = asyncio.Event()
    pid = None
    released = False
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(blocker.dispose)
        connection = await cleanup.enter_async_context(blocker.connect())
        await connection.execute(sa.text("SELECT pg_advisory_lock(:key)"), {"key": key})

        class GatedSession:
            def __init__(self, session):
                self.session = session

            def __getattr__(self, name):
                return getattr(self.session, name)

            async def execute(self, statement, params=None, **kwargs):
                nonlocal pid
                sql = str(statement)
                if "SELECT p.attempt_id, b.ceiling_usd, held.seconds" in sql:
                    pid = await self.session.scalar(sa.text("SELECT pg_backend_pid()"))
                    await self.session.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
                    sql = (
                        "WITH expiry_gate AS MATERIALIZED (SELECT pg_advisory_xact_lock(:expiry_gate)) "
                        + sql.replace(
                            "FROM provider_attempt_evidence p",
                            "FROM provider_attempt_evidence p CROSS JOIN expiry_gate",
                        )
                    )
                    statement = sa.text(sql)
                    params = {**params, "expiry_gate": key}
                    started.set()
                return await self.session.execute(statement, params, **kwargs)

        @asynccontextmanager
        async def gated_sessions():
            async with sessions() as session:
                yield GatedSession(session)

        async def wait_until_blocked():
            async with asyncio.timeout(5):
                await started.wait()
                while not await connection.scalar(
                    sa.text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks "
                        "WHERE pid = :pid AND locktype = 'advisory' AND NOT granted)"
                    ),
                    {"pid": pid},
                ):
                    await asyncio.sleep(0)

        async def release():
            nonlocal released
            if not released:
                assert await connection.scalar(sa.text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                released = True

        try:
            yield SimpleNamespace(sessions=gated_sessions, wait_until_blocked=wait_until_blocked, release=release)
        finally:
            await release()

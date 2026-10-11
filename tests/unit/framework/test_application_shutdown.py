"""Application shutdown must finish even when a shared vector pool cannot drain."""

import asyncio
from functools import partial

import pytest

from framework.bootstrap.startup import Application
import framework.database.connection as connection
import framework.knowledge.vectordb.pgvector_db as pgvector_db

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _StuckPool:
    terminated = False

    async def close(self) -> None:
        await asyncio.Event().wait()

    def terminate(self) -> None:
        self.terminated = True


def _initialized_application() -> Application:
    application = Application.__new__(Application)
    application._initialized = True
    application._deferred_prewarm_tasks = {}
    application.registry = None
    return application


async def test_shutdown_completes_when_a_vector_pool_borrower_is_stuck(monkeypatch):
    closed_databases = []

    async def close_database() -> None:
        closed_databases.append(True)

    pool = _StuckPool()
    monkeypatch.setattr(connection, "close_database", close_database)
    monkeypatch.setattr(
        pgvector_db, "close_shared_pools", partial(pgvector_db.close_shared_pools, timeout_seconds=0.05)
    )
    monkeypatch.setitem(pgvector_db._shared_pools, "stuck-dsn", pool)
    application = _initialized_application()

    await application.shutdown()

    assert closed_databases == [True]
    assert pool.terminated
    assert "stuck-dsn" not in pgvector_db._shared_pools
    assert application.is_initialized() is False


async def test_shutdown_reports_the_database_close_error_not_the_vector_drain_timeout(monkeypatch):
    async def close_database() -> None:
        raise RuntimeError("database close failed")

    monkeypatch.setattr(connection, "close_database", close_database)
    monkeypatch.setattr(
        pgvector_db, "close_shared_pools", partial(pgvector_db.close_shared_pools, timeout_seconds=0.05)
    )
    monkeypatch.setitem(pgvector_db._shared_pools, "stuck-dsn", _StuckPool())

    with pytest.raises(RuntimeError, match="database close failed"):
        await _initialized_application().shutdown()

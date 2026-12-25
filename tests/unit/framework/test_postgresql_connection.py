from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from agentflow_core.database import operator
from agentflow_core.database.base import DatabaseConfig
import agentflow_core.database.postgresql as postgresql_module
from agentflow_core.database.postgresql import PostgreSQLSessionPool


async def test_initialize_passes_pool_hygiene_options_to_sqlalchemy(monkeypatch):
    captured: dict[str, object] = {}
    fake_engine = SimpleNamespace(sync_engine=object())
    fake_factory = object()

    def fake_create_async_engine(url: str, **kwargs):
        captured["url"] = url
        captured["engine_kwargs"] = kwargs
        return fake_engine

    def fake_sessionmaker(**kwargs):
        captured["sessionmaker_kwargs"] = kwargs
        return fake_factory

    monkeypatch.setattr(postgresql_module, "create_async_engine", fake_create_async_engine)
    monkeypatch.setattr(postgresql_module, "sessionmaker", fake_sessionmaker)
    monkeypatch.setattr(
        postgresql_module,
        "install_connection_metrics",
        lambda engine, **_kwargs: captured.update(metrics_engine=engine),
    )

    db = PostgreSQLSessionPool(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://u:p@h:5432/db",
            pool_size=2,
            max_overflow=0,
            pool_timeout=7,
            pool_recycle=300,
            pool_pre_ping=True,
            pool_use_lifo=True,
            pgbouncer_mode=False,
        )
    )

    await db.initialize()

    assert captured["url"].render_as_string(hide_password=False) == "postgresql+agentflow_asyncpg://u:p@h:5432/db"
    assert captured["engine_kwargs"] == {
        "pool_size": 2,
        "max_overflow": 0,
        "pool_timeout": 7,
        "pool_recycle": 300,
        "pool_pre_ping": True,
        "pool_use_lifo": True,
        "echo": False,
        "hide_parameters": True,
        "connect_args": {"server_settings": {"timezone": "UTC"}},
    }
    assert captured["sessionmaker_kwargs"] == {
        "bind": fake_engine,
        "class_": postgresql_module.AsyncSession,
        "expire_on_commit": False,
    }
    assert db.async_session_factory is fake_factory
    assert captured["metrics_engine"] is fake_engine.sync_engine


async def test_close_disposes_engine_and_clears_session_factory():
    class FakeEngine:
        def __init__(self):
            self.disposed = False

        async def dispose(self):
            self.disposed = True

    db = PostgreSQLSessionPool(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://u:p@h:5432/db",
        )
    )
    engine = FakeEngine()
    session_factory = object()
    db.engine = cast(AsyncEngine, engine)
    db._async_session_factory = session_factory

    await db.close()

    assert engine.disposed is True
    assert db.engine is None
    with pytest.raises(RuntimeError, match="Database not initialized"):
        _ = db.async_session_factory


async def test_initialize_disposes_engine_when_sessionmaker_fails(monkeypatch):
    class FakeEngine:
        def __init__(self):
            self.disposed = False

        async def dispose(self):
            self.disposed = True

    fake_engine = FakeEngine()

    def fake_create_async_engine(*args, **kwargs):
        return fake_engine

    def broken_sessionmaker(**kwargs):
        raise RuntimeError("session factory failed")

    monkeypatch.setattr(postgresql_module, "create_async_engine", fake_create_async_engine)
    monkeypatch.setattr(postgresql_module, "sessionmaker", broken_sessionmaker)
    db = PostgreSQLSessionPool(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://u:p@h:5432/db",
        )
    )

    with pytest.raises(RuntimeError, match="session factory failed"):
        await db.initialize()

    assert fake_engine.disposed is True
    assert db.engine is None
    with pytest.raises(RuntimeError, match="Database not initialized"):
        _ = db.async_session_factory


async def test_operator_audit_engine_hides_bound_parameters(monkeypatch):
    captured: dict[str, object] = {}

    class _Stop(Exception):
        pass

    def fake_create_async_engine(url: str, **kwargs):
        captured.update(kwargs)
        raise _Stop

    for name in ("AURORA_ENDPOINT", "AURORA_USERNAME", "AURORA_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@h:5432/control")
    monkeypatch.setattr(operator, "create_async_engine", fake_create_async_engine)

    with pytest.raises(_Stop):
        async with operator.readonly_tenant_connection("acme"):
            pass

    assert captured["hide_parameters"] is True


def test_session_pool_exposes_only_the_tenant_registry_lifecycle():
    assert {name for name in dir(PostgreSQLSessionPool) if not name.startswith("_")} == {
        "initialize",
        "close",
        "async_session_factory",
    }

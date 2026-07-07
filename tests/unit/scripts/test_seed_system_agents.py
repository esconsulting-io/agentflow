from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError
from framework.database.connection import get_current_tenant, set_current_tenant
from scripts import seed_system_agents, sync_system_catalog


def test_resolve_tenant_name_prefers_tenant_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TENANT", "syncly")

    assert seed_system_agents._resolve_tenant_name("postgresql://user:pass@localhost/ignored") == "syncly"


def test_resolve_tenant_name_falls_back_to_database_url_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TENANT", raising=False)

    assert seed_system_agents._resolve_tenant_name("postgresql://user:pass@localhost/syncly") == "syncly"


@pytest.mark.asyncio
async def test_bootstrap_system_data_binds_tenant_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TENANT", "syncly")
    set_current_tenant(None)
    observed: dict[str, str | None] = {}
    db = object()

    async def get_database():
        observed["get_database_tenant"] = get_current_tenant()
        return db

    async def bootstrap_tenant(received_db):
        observed["bootstrap_tenant"] = get_current_tenant()
        observed["received_expected_db"] = "yes" if received_db is db else "no"
        return SimpleNamespace(errors=[])

    monkeypatch.setattr("framework.database.connection.get_database", get_database)
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", bootstrap_tenant)

    result = await seed_system_agents._bootstrap_system_data("postgresql://user:pass@localhost/ignored")

    assert result.errors == []
    assert observed == {
        "get_database_tenant": "syncly",
        "bootstrap_tenant": "syncly",
        "received_expected_db": "yes",
    }
    assert get_current_tenant() is None


@pytest.mark.asyncio
async def test_sync_system_catalog_main_handles_tenant_bootstrap_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/syncly")
    monkeypatch.setattr(sync_system_catalog, "register_runtime_catalog_modules", lambda: None)

    async def sync_system_catalog_failure(_database_url: str):
        raise TenantBootstrapError(BootstrapResult(errors=["agent upsert failed"]))

    monkeypatch.setattr(sync_system_catalog, "_sync_system_catalog", sync_system_catalog_failure)

    assert await sync_system_catalog.main() == 1


@pytest.mark.asyncio
async def test_sync_system_catalog_main_handles_database_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/syncly")
    monkeypatch.setattr(sync_system_catalog, "register_runtime_catalog_modules", lambda: None)

    async def sync_system_catalog_failure(_database_url: str):
        raise SQLAlchemyError("db failed")

    monkeypatch.setattr(sync_system_catalog, "_sync_system_catalog", sync_system_catalog_failure)

    assert await sync_system_catalog.main() == 1

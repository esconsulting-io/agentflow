from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError

from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError
from framework.database.connection import get_current_tenant, set_current_tenant
from scripts import sync_system_catalog


def test_resolve_tenant_name_prefers_tenant_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TENANT", "syncly")

    assert sync_system_catalog._resolve_tenant_name("postgresql://user:pass@localhost/ignored") == "syncly"


def test_resolve_tenant_name_falls_back_to_database_url_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TENANT", raising=False)

    assert sync_system_catalog._resolve_tenant_name("postgresql://user:pass@localhost/syncly") == "syncly"


@pytest.mark.asyncio
async def test_sync_system_catalog_binds_tenant_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TENANT", "syncly")
    set_current_tenant(None)
    observed: dict[str, str | None] = {}
    db = object()

    async def get_database():
        observed["get_database_tenant"] = get_current_tenant()
        return db

    async def bootstrap_tenant(received_db, *, select_revision, compatible_revisions):
        assert select_revision is True
        assert compatible_revisions is None
        observed["bootstrap_tenant"] = get_current_tenant()
        observed["received_expected_db"] = "yes" if received_db is db else "no"
        return SimpleNamespace(errors=[])

    monkeypatch.setattr("framework.database.connection.get_database", get_database)
    monkeypatch.setattr("framework.bootstrap.tenant_bootstrap.bootstrap_tenant", bootstrap_tenant)

    result = await sync_system_catalog._sync_system_catalog("postgresql://user:pass@localhost/ignored")

    assert result.errors == []
    assert observed == {
        "get_database_tenant": "syncly",
        "bootstrap_tenant": "syncly",
        "received_expected_db": "yes",
    }
    assert get_current_tenant() is None


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(TenantBootstrapError(BootstrapResult(errors=["agent upsert failed"])), id="bootstrap"),
        pytest.param(SQLAlchemyError("db failed"), id="database"),
    ],
)
@pytest.mark.asyncio
async def test_sync_system_catalog_main_handles_sync_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/syncly")
    monkeypatch.setattr(sync_system_catalog, "register_runtime_catalog_modules", lambda: None)

    async def sync_system_catalog_failure(_database_url: str, *, compatible_revisions):
        assert compatible_revisions is None
        raise error

    monkeypatch.setattr(sync_system_catalog, "_sync_system_catalog", sync_system_catalog_failure)

    assert await sync_system_catalog.main([]) == 1


@pytest.mark.asyncio
async def test_sync_system_catalog_reports_contention_as_incomplete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/syncly")
    monkeypatch.setattr(sync_system_catalog, "register_runtime_catalog_modules", lambda: None)

    async def deferred(_database_url: str, *, compatible_revisions):
        return BootstrapResult(deferred=True)

    monkeypatch.setattr(sync_system_catalog, "_sync_system_catalog", deferred)
    assert await sync_system_catalog.main([]) == 1


@pytest.mark.parametrize(
    ("argv", "env", "expected"),
    [
        pytest.param([], None, None, id="default-keeps-previous-revision"),
        pytest.param(["--strict"], None, (), id="strict-flag"),
        pytest.param([], "true", (), id="strict-env"),
        pytest.param(["--compatible-revision", "a" * 64], None, ("a" * 64,), id="explicit-list"),
    ],
)
@pytest.mark.asyncio
async def test_sync_system_catalog_selects_the_requested_compatibility(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], env: str | None, expected: tuple[str, ...] | None
) -> None:
    """The deploy runner passes no arguments: that must not fence the previous image."""
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/syncly")
    monkeypatch.setattr(sync_system_catalog, "register_runtime_catalog_modules", lambda: None)
    if env is None:
        monkeypatch.delenv("CATALOG_SYNC_STRICT", raising=False)
    else:
        monkeypatch.setenv("CATALOG_SYNC_STRICT", env)
    received = []

    async def sync(_database_url: str, *, compatible_revisions):
        received.append(compatible_revisions)
        return BootstrapResult()

    monkeypatch.setattr(sync_system_catalog, "_sync_system_catalog", sync)

    assert await sync_system_catalog.main(argv) == 0
    assert received == [expected]


@pytest.mark.asyncio
async def test_sync_system_catalog_rejects_strict_with_an_explicit_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CATALOG_SYNC_STRICT", "true")
    with pytest.raises(SystemExit):
        await sync_system_catalog.main(["--compatible-revision", "a" * 64])

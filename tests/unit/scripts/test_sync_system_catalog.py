from __future__ import annotations

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError

from config import settings as config_settings
from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapError
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.extensions import extension_registry
from framework.extensions.contributions import extension_contribution_registry
from framework.plugins import plugin_registry
from framework.registry import tool_registry
from scripts import sync_system_catalog


def test_maintenance_discovers_extension_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A maintenance process must converge extension contributions as well as core."""
    (tmp_path / "catalog_probe.py").write_text(
        "from framework.extensions.contracts import AgentFlowExtension\n"
        "from framework.registry import tool_registry\n"
        "from framework.tools.tool import Tool\n"
        "def register():\n"
        "    tool_registry.register_tool(Tool(name='catalog_probe', description='Probe', func=lambda: None))\n"
        "extension = AgentFlowExtension(id='catalog-probe', version='1.0.0', register=register)\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(config_settings, "AGENTFLOW_EXTENSION_MODULES", ["catalog_probe"])
    assert tool_registry.get_tool("catalog_probe") is None

    extensions_snapshot = extension_registry.snapshot()
    contributions_snapshot = extension_contribution_registry.snapshot()
    providers_snapshot = plugin_registry.snapshot()
    try:
        sync_system_catalog.register_runtime_catalog_modules()

        probe = tool_registry.get_tool("catalog_probe")
        assert probe is not None
        assert probe.name == "catalog_probe"
    finally:
        # Built-in tools the call imported stay registered, matching their cached
        # modules; only the extension's own registration is withdrawn.
        with tool_registry._lock:
            removed = tool_registry._tools_by_name.pop("catalog_probe", None)
            if removed is not None:
                tool_registry._tools_by_id.pop(removed.id, None)
        extension_contribution_registry.restore(contributions_snapshot)
        extension_registry.restore(extensions_snapshot)
        plugin_registry.restore(providers_snapshot)
        sys.modules.pop("catalog_probe", None)


def test_resolve_tenant_name_prefers_tenant_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TENANT", "contoso")

    assert sync_system_catalog._resolve_tenant_name("postgresql://user:pass@localhost/ignored") == "contoso"


def test_resolve_tenant_name_falls_back_to_database_url_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TENANT", raising=False)

    assert sync_system_catalog._resolve_tenant_name("postgresql://user:pass@localhost/contoso") == "contoso"


@pytest.mark.asyncio
async def test_sync_system_catalog_binds_tenant_context(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TENANT", "contoso")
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

    result = await sync_system_catalog._sync_system_catalog("postgresql://user:pass@localhost/ignored")

    assert result.errors == []
    assert observed == {
        "get_database_tenant": "contoso",
        "bootstrap_tenant": "contoso",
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
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/contoso")
    monkeypatch.setattr(sync_system_catalog, "register_runtime_catalog_modules", lambda: None)

    async def sync_system_catalog_failure(_database_url: str):
        raise error

    monkeypatch.setattr(sync_system_catalog, "_sync_system_catalog", sync_system_catalog_failure)

    assert await sync_system_catalog.main() == 1


@pytest.mark.asyncio
async def test_sync_system_catalog_main_fails_on_deferred_convergence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:pass@localhost/contoso")
    monkeypatch.setattr(sync_system_catalog, "register_runtime_catalog_modules", lambda: None)

    async def deferred(_database_url: str):
        return BootstrapResult(deferred=True)

    monkeypatch.setattr(sync_system_catalog, "_sync_system_catalog", deferred)

    assert await sync_system_catalog.main() == 1

from __future__ import annotations

from pathlib import Path
import sys

import pytest
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapDeferred, TenantBootstrapError
from agentflow_core.config import settings as config_settings
from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.database.connection import get_current_tenant, set_current_tenant
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.plugins.registry import plugin_registry
from agentflow_core.scripts import sync_system_catalog
from agentflow_core.tools.registry import tool_registry


def test_maintenance_discovers_extension_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A maintenance process must converge extension contributions as well as core."""
    (tmp_path / "catalog_probe.py").write_text(
        "from agentflow_core.extensions.contracts import AgentFlowExtension\n"
        "from agentflow_core.tools.registry import tool_registry\n"
        "from agentflow_core.tools.tool import Tool\n"
        "def register():\n"
        "    tool_registry.register_tool(Tool(name='catalog_probe', description='Probe', func=lambda: None))\n"
        "extension = AgentFlowExtension(id='catalog-probe', version='1.0.0', register=register)\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_EXTENSION_MODULES", ["catalog_probe"])
    assert tool_registry.get_tool("catalog_probe") is None

    extensions_snapshot = extension_registry.snapshot()
    contributions_snapshot = extension_contribution_registry.snapshot()
    providers_snapshot = plugin_registry.snapshot()
    # Restoring drops any composition an earlier test remembered for another configuration.
    extension_registry.restore(extensions_snapshot)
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
        return BootstrapResult()

    monkeypatch.setattr("agentflow_core.database.connection.get_database", get_database)
    monkeypatch.setattr("agentflow_core.bootstrap.tenant_bootstrap.bootstrap_tenant", bootstrap_tenant)

    result = await sync_system_catalog._sync_system_catalog("postgresql://user:pass@localhost/ignored")

    assert result == BootstrapResult()
    assert observed == {
        "get_database_tenant": "contoso",
        "bootstrap_tenant": "contoso",
        "received_expected_db": "yes",
    }
    assert get_current_tenant() is None


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(TenantBootstrapError("contoso", "system agents", RuntimeError("upsert failed")), id="bootstrap"),
        pytest.param(TenantBootstrapDeferred("contoso"), id="deferred"),
        pytest.param(SQLAlchemyError("db failed"), id="database"),
    ],
)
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

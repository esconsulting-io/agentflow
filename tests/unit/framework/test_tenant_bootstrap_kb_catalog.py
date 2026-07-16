from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.knowledge.system_kbs import SystemKBSpec


@pytest.mark.asyncio
async def test_bootstrap_tenant_syncs_system_kb_catalog_without_reindex(monkeypatch: pytest.MonkeyPatch) -> None:
    db = object()
    source_spec = SystemKBSpec(
        id="22222222-2222-2222-2222-222222222222",
        name="Source Playbook",
        description="Source-backed playbook",
        agents=("MainAgent",),
        is_public=True,
        source_path="knowledge_bases/source_playbook.md",
        config={"source_type": "file"},
    )
    observed: dict[str, Any] = {}

    monkeypatch.setattr(tenant_bootstrap.AgentFactory, "ensure_implementations_registered", lambda: None)
    monkeypatch.setattr(tenant_bootstrap, "_upsert_system_agents", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_delete_orphaned_system_agents", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_relationships", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_tenant_tools", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_resource_catalog", AsyncMock(return_value=(0, 0)))
    monkeypatch.setattr(tenant_bootstrap, "_sync_guardrail_catalog", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_sub_agent_counts", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_sync_prompt_defaults", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "_seed_scheduled_jobs", AsyncMock(return_value=0))
    monkeypatch.setattr(tenant_bootstrap, "load_tenant_system_kb_specs", AsyncMock(return_value=[source_spec]))
    monkeypatch.setattr("framework.database.connection.get_current_tenant", lambda: "syncly")

    async def sync_catalog(received_db: object, *, specs: list[SystemKBSpec]) -> dict[str, int]:
        observed["db"] = received_db
        observed["specs"] = specs
        return {
            "kbs_upserted": 1,
            "kbs_deactivated": 0,
            "kb_assignments_created": 1,
            "kb_assignments_pruned": 0,
        }

    async def fail_reindex(*_args: object, **_kwargs: object) -> dict[str, int]:
        raise AssertionError("bootstrap_tenant must not reindex system KB sources")

    monkeypatch.setattr("framework.knowledge.system_kbs.sync_system_kb_catalog", sync_catalog)
    monkeypatch.setattr("framework.knowledge.system_kbs.reindex_system_kb_sources", fail_reindex)

    result = await bootstrap_tenant(db)

    assert result.kbs_synced == 1
    assert observed == {"db": db, "specs": [source_spec]}


@pytest.mark.asyncio
async def test_load_tenant_system_kb_specs_rejects_async_seed_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    async def load_seed_kb_kwargs(_tenant_name: str) -> list[dict]:
        return []

    async def apply_seed_kbs(_kwargs_list: list[dict]) -> None:
        raise AssertionError("async seed application must be rejected before the registry lock")

    monkeypatch.setattr("framework.bootstrap.seed_kbs.load_seed_kb_kwargs", load_seed_kb_kwargs)
    monkeypatch.setattr("framework.bootstrap.seed_kbs.apply_seed_kbs", apply_seed_kbs)

    with pytest.raises(RuntimeError, match="apply_seed_kbs must remain synchronous and in-memory"):
        await tenant_bootstrap.load_tenant_system_kb_specs("syncly")

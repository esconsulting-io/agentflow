"""Metadata catalog reads keep the registry's tenant-readiness and error contracts."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.endpoints import subagents
import framework.agents.database_registry as registry_module
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.agents.sub_agent import SubAgent
from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapDeferred
from framework.models.agent_models import AgentConfig
from framework.services import agent_catalog_service as catalog
from framework.services.agent_relationship_authority_service import ActiveSubAgentRelationship
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments

pytestmark = pytest.mark.unit

MAIN_ID = "00000000-0000-0000-0000-000000000001"


class _UnconvergedDb:
    """A tenant whose system agents only exist after bootstrap has run."""

    def __init__(self) -> None:
        self.rows: list[AgentConfig] = []
        self.sessions = 0

    @asynccontextmanager
    async def async_session_factory(self):
        self.sessions += 1
        yield object()

    async def list_agents(self, **_kwargs):
        return list(self.rows)

    async def get_knowledge_bases_by_agent_ids(self, agent_ids, **_kwargs):
        return {agent_id: [] for agent_id in agent_ids}


def _wire_unconverged_tenant(monkeypatch, *, deferred: bool = False) -> tuple[_UnconvergedDb, list[int]]:
    db = _UnconvergedDb()
    bootstraps: list[int] = []

    async def get_database():
        return db

    async def bootstrap(target):
        # The catalog lease must not be open while bootstrap converges the tenant.
        assert target.sessions == 0
        bootstraps.append(1)
        if deferred:
            return BootstrapResult(deferred=True)
        target.rows.append(AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True))
        return BootstrapResult(agents_upserted=1)

    async def no_assignments(_db, agent_ids, **_kwargs):
        return {agent_id: ActiveAgentToolAssignments(agent_id=agent_id, agent_name="") for agent_id in agent_ids}

    async def no_relationships(_db, agent_ids, **_kwargs):
        return dict.fromkeys(agent_ids, ())

    async def no_skills(_db, agent_ids, **_kwargs):
        return dict.fromkeys(agent_ids, 0)

    async def no_overrides(**_kwargs):
        return {}

    monkeypatch.setattr(registry_module, "get_database", get_database)
    monkeypatch.setattr(catalog, "get_database", get_database)
    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", bootstrap)
    monkeypatch.setattr(catalog, "get_active_agent_tool_assignments", no_assignments)
    monkeypatch.setattr(catalog, "get_active_sub_agent_relationships", no_relationships)
    monkeypatch.setattr(catalog, "count_skills_by_agent_ids", no_skills)
    monkeypatch.setattr(catalog, "get_agent_display_name_overrides", no_overrides)
    return db, bootstraps


@pytest.mark.asyncio
async def test_first_listing_bootstraps_the_tenant_once_before_its_lease(monkeypatch):
    db, bootstraps = _wire_unconverged_tenant(monkeypatch)
    registry = DatabaseBackedRegistry()

    listed = await catalog.list_agent_catalog(registry)
    assert [entry.name for entry, _payload in listed] == ["MainAgent"]
    assert bootstraps == [1]

    sessions_after_first = db.sessions
    await catalog.list_agent_catalog(registry)
    assert bootstraps == [1]
    assert db.sessions == sessions_after_first + 1


@pytest.mark.asyncio
async def test_listing_honors_deferred_bootstrap_backoff(monkeypatch):
    db, bootstraps = _wire_unconverged_tenant(monkeypatch, deferred=True)
    registry = DatabaseBackedRegistry()
    registry._defer_tenant_bootstrap(registry._tenant_key())

    with pytest.raises(TenantBootstrapDeferred):
        await catalog.list_agent_catalog(registry)
    assert bootstraps == []
    assert db.sessions == 0


@pytest.mark.asyncio
async def test_sub_agent_listing_bootstraps_before_reading_the_parent(monkeypatch):
    _db, _bootstraps = _wire_unconverged_tenant(monkeypatch, deferred=True)
    registry = DatabaseBackedRegistry()
    registry._defer_tenant_bootstrap(registry._tenant_key())

    async def allow(_user):
        return None

    monkeypatch.setattr(subagents, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(subagents, "_require_user_or_sub_agent_control_plane_admin", allow)
    with pytest.raises(TenantBootstrapDeferred):
        await subagents.list_sub_agents(id=MAIN_ID, include_disabled=False, current_user=object())


class _ReadyRegistry:
    async def ensure_tenant_ready(self) -> None:
        return None

    def cached_performance_stats(self, _agent_id: str):
        return None


@pytest.mark.asyncio
async def test_listing_reports_database_failure_as_registry_unavailable(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)

    async def pool_exhausted(**_kwargs):
        raise PoolTimeout("QueuePool limit reached")

    monkeypatch.setattr(db, "list_agents", pool_exhausted)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.list_agent_catalog(_ReadyRegistry())
    assert raised.value.operation == "list_active_agents"
    assert isinstance(raised.value.__cause__, PoolTimeout)


@pytest.mark.asyncio
async def test_agent_lookup_reports_database_failure_as_registry_unavailable(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)

    async def pool_exhausted(_agent_id, **_kwargs):
        raise PoolTimeout("QueuePool limit reached")

    monkeypatch.setattr(db, "get_agent", pool_exhausted, raising=False)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.get_active_agent_config(MAIN_ID, session=object())
    assert raised.value.operation == "get_agent_by_id"
    assert raised.value.agent_id == MAIN_ID


@pytest.mark.asyncio
async def test_agent_lookup_reports_invalid_metadata_as_registry_unavailable(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)

    async def invalid_parent(agent_id, **_kwargs):
        return AgentConfig(
            id=agent_id, name="custom_parent", is_system_agent=False, metadata={"require_approval": "yes"}
        )

    monkeypatch.setattr(db, "get_agent", invalid_parent, raising=False)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.get_active_agent_config(MAIN_ID, session=object())
    assert raised.value.operation == "get_agent_by_id"
    assert isinstance(raised.value.__cause__, ValueError)


@pytest.mark.asyncio
async def test_listing_skips_only_the_parent_whose_child_availability_check_fails(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    db.rows = [
        AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True),
        AgentConfig(id="parent", name="custom_parent", is_system_agent=False),
        AgentConfig(id="child", name="custom_child", is_system_agent=False),
        AgentConfig(id="healthy", name="custom_healthy", is_system_agent=False),
    ]

    async def relationships(_db, agent_ids, **_kwargs):
        edges = {"parent": (ActiveSubAgentRelationship(child_id="child", child_name="custom_child", fingerprint="f"),)}
        return {agent_id: edges.get(agent_id, ()) for agent_id in agent_ids}

    async def availability(child_name, **_kwargs):
        raise RuntimeError(f"availability resolver failed for {child_name}")

    monkeypatch.setattr(catalog, "get_active_sub_agent_relationships", relationships)
    monkeypatch.setattr(catalog, "agent_available_for_integrations", availability)
    monkeypatch.setattr(catalog, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)

    listed = await catalog.list_agent_catalog(_ReadyRegistry())
    assert [entry.name for entry, _payload in listed] == ["MainAgent", "custom_child", "custom_healthy"]


@pytest.mark.asyncio
async def test_sub_agent_entries_keep_the_keys_of_a_loaded_sub_agent(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    helper = AgentConfig(id="helper", name="custom_helper", description="Researches accounts", is_system_agent=False)
    db.rows = [AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True), helper]

    payloads = {entry.name: payload for entry, payload in await catalog.list_agent_catalog(_ReadyRegistry())}

    loaded = SubAgent(config=helper, llm_service=None).to_dict()
    endpoint_keys = {
        "id",
        "tool_count",
        "skill_count",
        "can_be_chat_root",
        "status",
        "prompt_chips",
        "prompt_chips_source",
        "default_prompt_chips",
    }
    assert set(payloads["custom_helper"]) == set(loaded) | endpoint_keys
    assert payloads["custom_helper"]["parent_agent_id"] is None
    assert payloads["custom_helper"]["sub_agent_type"] == "sub_agent"
    assert payloads["custom_helper"]["tool_definition"] == loaded["tool_definition"]
    assert payloads["custom_helper"]["tool_definition"]["function"]["parameters"]["required"] == ["message"]
    assert not {"parent_agent_id", "tool_definition", "sub_agent_type"} & set(payloads["MainAgent"])

    # The projection hands out copies; a caller mutating one must not poison the next read.
    payloads["custom_helper"]["tool_definition"]["function"]["parameters"].clear()
    again = {entry.name: payload for entry, payload in await catalog.list_agent_catalog(_ReadyRegistry())}
    assert again["custom_helper"]["tool_definition"] == loaded["tool_definition"]


@pytest.mark.asyncio
async def test_system_agent_metadata_is_not_validated_as_user_approval_policy(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    main = AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True, metadata={"require_approval": "yes"})
    db.rows = [main]

    async def get_agent(_agent_id, **_kwargs):
        return main

    monkeypatch.setattr(db, "get_agent", get_agent, raising=False)
    # The execution build never read require_approval from a system agent's
    # metadata, so the row neither hides the agent nor fails its lookup.
    assert (await catalog.get_active_agent_config(MAIN_ID, session=object())).id == MAIN_ID
    assert [entry.name for entry, _payload in await catalog.list_agent_catalog(_ReadyRegistry())] == ["MainAgent"]

"""Metadata catalog reads keep the registry's tenant-readiness and error contracts."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.endpoints import subagents
from app.endpoints.management import _build_agent_config_response
import framework.agents.database_registry as registry_module
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.agents.sub_agent import SubAgent
from framework.bootstrap import tenant_bootstrap
from framework.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapDeferred
from framework.extensions.contributions import extension_contribution_registry
from framework.models.agent_models import AgentConfig
from framework.services import agent_catalog_service as catalog
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments

pytestmark = pytest.mark.unit

MAIN_ID = "00000000-0000-0000-0000-000000000001"


class _Result:
    def __init__(self, rows) -> None:
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows


class _CatalogDb:
    """Catalog rows served from memory; every read shares the caller's lease."""

    def __init__(self) -> None:
        self.rows: list[AgentConfig] = []
        self.children: dict[str, list[str]] = {}
        self.sessions = 0
        self.tool_rows = []

    @asynccontextmanager
    async def async_session_factory(self):
        self.sessions += 1
        yield self

    async def connection(self, **_kwargs):
        return self

    async def list_agents(self, **_kwargs):
        return list(self.rows)

    async def list_agent_identities(self):
        return [(row.id, row.name) for row in self.rows]

    async def execute(self, _statement, _params=None):
        """Answer the catalog projection."""
        return _Result(
            [
                {
                    **row.model_dump(),
                    "tool_rows": self.tool_rows,
                    "child_names": self.children.get(row.id, []),
                    "child_malformed": False,
                    "kb_count": 0,
                    "skill_count": 0,
                }
                for row in await self.list_agents()
            ]
        )


def _wire_unconverged_tenant(monkeypatch, *, deferred: bool = False) -> tuple[_CatalogDb, list[int]]:
    db = _CatalogDb()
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

    async def no_overrides(**_kwargs):
        return {}

    monkeypatch.setattr(registry_module, "get_database", get_database)
    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", bootstrap)
    monkeypatch.setattr(catalog, "get_database", get_database)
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
async def test_listing_and_config_count_the_same_visible_assignments(monkeypatch):
    db, _ = _wire_unconverged_tenant(monkeypatch)
    db.tool_rows = [
        {"name": n, "source": "custom", "assignment_valid": True, "catalog_valid": True}
        for n in ["visible_tool", "hidden_tool"]
    ]
    assignments = ActiveAgentToolAssignments(
        agent_id=MAIN_ID,
        agent_name="MainAgent",
        tool_ids=("00000000-0000-0000-0000-000000000002", "00000000-0000-0000-0000-000000000003"),
        tool_fingerprints=(("visible_tool", "visible"), ("hidden_tool", "hidden")),
    )

    monkeypatch.setattr(
        extension_contribution_registry, "hidden_catalog_tool_names", lambda: frozenset({"hidden_tool"})
    )

    listed = await catalog.list_agent_catalog(DatabaseBackedRegistry())

    assert [(entry.name, payload["tool_count"]) for entry, payload in listed] == [("MainAgent", 1)]
    entry = listed[0][0]
    agent = SimpleNamespace(
        name=entry.name,
        description="Main agent",
        icon="sparkles",
        config=entry.config,
        list_sub_agents=lambda: [],
    )
    config = _build_agent_config_response(agent, [], [], [], [], assignments)
    assert config.tool_count == listed[0][1]["tool_count"]
    assert config.tool_ids == [assignments.tool_ids[0]]
    assert assignments.tool_names == ("visible_tool", "hidden_tool")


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
async def test_listing_skips_only_the_parent_whose_child_availability_check_fails(monkeypatch, caplog):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    db.rows = [
        AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True),
        AgentConfig(id="parent", name="custom_parent", is_system_agent=False),
        AgentConfig(id="child", name="custom_child", is_system_agent=False),
        AgentConfig(id="healthy", name="custom_healthy", is_system_agent=False),
    ]

    db.children = {"parent": ["custom_child"]}

    async def availability(child_name, **_kwargs):
        raise RuntimeError(f"availability resolver failed for {child_name}: synthetic-secret-do-not-log")

    monkeypatch.setattr(catalog, "agent_available_for_integrations", availability)
    monkeypatch.setattr(catalog, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)

    listed = await catalog.list_agent_catalog(_ReadyRegistry())
    assert [entry.name for entry, _payload in listed] == ["MainAgent", "custom_child", "custom_healthy"]
    assert "Skipping agent 'parent'" in caplog.text
    assert "synthetic-secret-do-not-log" not in caplog.text
    assert not any(record.exc_info for record in caplog.records if "Skipping agent" in record.message)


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


@pytest.mark.asyncio
async def test_settings_identity_lookup_keeps_the_registry_error_contract(monkeypatch):
    """The settings read routes resolve their agent through this entry lookup."""
    db, _ = _wire_unconverged_tenant(monkeypatch)

    async def pool_exhausted(_agent_id, **_kwargs):
        raise PoolTimeout("QueuePool limit reached")

    monkeypatch.setattr(db, "get_agent", pool_exhausted, raising=False)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.get_active_agent_catalog_entry(MAIN_ID, session=object())
    assert (raised.value.operation, raised.value.agent_id) == ("get_agent_by_id", MAIN_ID)

    async def unreadable_row(_agent_id, **_kwargs):
        raise ValueError("AgentConfig rejected the persisted row")

    monkeypatch.setattr(db, "get_agent", unreadable_row, raising=False)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.get_active_agent_catalog_entry(MAIN_ID, session=object())
    assert isinstance(raised.value.__cause__, ValueError)
    assert raised.value.operation == "get_agent_by_id"

    async def invalid_user_agent(agent_id, **_kwargs):
        return AgentConfig(
            id=agent_id, name="custom_parent", is_system_agent=False, metadata={"require_approval": "yes"}
        )

    monkeypatch.setattr(db, "get_agent", invalid_user_agent, raising=False)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.get_active_agent_catalog_entry(MAIN_ID, session=object())
    assert isinstance(raised.value.__cause__, ValueError)

    async def system_agent(agent_id, **_kwargs):
        return AgentConfig(id=agent_id, name="MainAgent", is_system_agent=True, metadata={"require_approval": "yes"})

    monkeypatch.setattr(db, "get_agent", system_agent, raising=False)
    entry = await catalog.get_active_agent_catalog_entry(MAIN_ID, session=object())
    assert entry.name == "MainAgent"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_at", ["checkout", "read"])
async def test_metadata_lease_preserves_registry_unavailable_and_returns_the_session(failure_at):
    """A failed snapshot checkout/read stays retryable and always releases its owner."""
    closed = []
    session = SimpleNamespace(connection=AsyncMock())
    if failure_at == "checkout":
        session.connection.side_effect = PoolTimeout("QueuePool limit reached")

    @asynccontextmanager
    async def factory():
        try:
            yield session
        finally:
            closed.append(True)

    with pytest.raises(AgentRegistryUnavailable) as raised:
        async with catalog.agent_metadata_read_session(
            SimpleNamespace(async_session_factory=factory), agent_id=MAIN_ID
        ):
            raise PoolTimeout("Database read timed out")
    assert (raised.value.operation, raised.value.agent_id) == ("get_agent_by_id", MAIN_ID)
    assert isinstance(raised.value.__cause__, PoolTimeout)
    assert closed == [True]


@pytest.mark.asyncio
async def test_sub_agent_lookup_keeps_the_registry_error_contract(monkeypatch):
    """The sub-agent prompt reads resolve their target through this lookup."""
    db, _ = _wire_unconverged_tenant(monkeypatch)
    child_id = "00000000-0000-0000-0000-000000000002"

    async def rows(agent_id, **_kwargs):
        if agent_id == MAIN_ID:
            return AgentConfig(id=agent_id, name="MainAgent", is_system_agent=True)
        return AgentConfig(
            id=agent_id, name="custom_child", is_system_agent=False, metadata={"require_approval": "yes"}
        )

    async def assigned(child_ids, **_kwargs):
        return {child_ids[0]: [MAIN_ID]}

    monkeypatch.setattr(db, "get_agent", rows, raising=False)
    monkeypatch.setattr(catalog.SubAgentService, "list_active_parent_ids_by_child", assigned)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.get_active_sub_agent_catalog_entry(MAIN_ID, child_id, session=object())
    assert isinstance(raised.value.__cause__, ValueError)
    assert raised.value.agent_id == child_id

    async def pool_exhausted(_child_ids, **_kwargs):
        raise PoolTimeout("QueuePool limit reached")

    monkeypatch.setattr(catalog.SubAgentService, "list_active_parent_ids_by_child", pool_exhausted)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.get_active_sub_agent_catalog_entry(MAIN_ID, child_id, session=object())
    assert isinstance(raised.value.__cause__, PoolTimeout)

"""Metadata catalog reads keep the registry's tenant-readiness and error contracts."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import TimeoutError as PoolTimeout

from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.agents import catalog
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.app.endpoints import agents
from agentflow_core.app.endpoints.agents import AgentSummary
from agentflow_core.bootstrap import tenant_bootstrap
import agentflow_core.bootstrap.database_registry as registry_module
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_bootstrap import BootstrapResult, TenantBootstrapDeferred
from agentflow_core.catalog import agent_catalog_service
from agentflow_core.catalog.agent_tool_assignment_service import ActiveAgentToolAssignments
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.plugins.contributed_resources import contributed_resources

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
        self.tool_rows_by_agent: dict[str, list] = {}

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
                    "tool_rows": self.tool_rows_by_agent.get(row.id, self.tool_rows),
                    "child_names": self.children.get(row.id, []),
                    "parent_ids": [],
                    "kb_count": 0,
                    "skill_count": 0,
                }
                for row in await self.list_agents()
            ]
        )


def _wire_unconverged_tenant(monkeypatch, *, deferred: bool = False) -> tuple[_CatalogDb, list[int]]:
    monkeypatch.setenv("TENANT", "tenant")
    db = _CatalogDb()
    bootstraps: list[int] = []

    async def get_database():
        return db

    async def bootstrap(target):
        # The catalog lease must not be open while bootstrap converges the tenant.
        assert target.sessions == 0
        bootstraps.append(1)
        if deferred:
            raise TenantBootstrapDeferred("tenant")
        target.rows.append(AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True))
        return BootstrapResult(agents_upserted=1)

    async def no_overrides(**_kwargs):
        return {}

    monkeypatch.setattr(registry_module, "get_database", get_database)
    monkeypatch.setattr(registry_module, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", bootstrap)
    monkeypatch.setattr(catalog, "get_database", get_database)
    monkeypatch.setattr(agent_catalog_service, "get_database", get_database)
    monkeypatch.setattr(agent_catalog_service, "get_agent_display_name_overrides", no_overrides)
    return db, bootstraps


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

    monkeypatch.setattr(contributed_resources, "hidden_catalog_tool_names", lambda: frozenset({"hidden_tool"}))

    listed = await catalog.list_agent_catalog(DatabaseBackedRegistry())

    assert [(entry.name, payload["tool_count"]) for entry, payload in listed] == [("MainAgent", 1)]
    assert assignments.tool_names == ("visible_tool", "hidden_tool")


async def test_listing_honors_deferred_bootstrap_backoff(monkeypatch):
    db, bootstraps = _wire_unconverged_tenant(monkeypatch, deferred=True)
    registry = DatabaseBackedRegistry()
    with pytest.raises(TenantBootstrapDeferred):
        await registry.bootstrap_current_tenant(db)
    bootstraps.clear()

    with pytest.raises(TenantBootstrapDeferred):
        await catalog.list_agent_catalog(registry)
    assert bootstraps == []
    assert db.sessions == 0


async def test_sub_agent_listing_bootstraps_before_reading_the_parent(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch, deferred=True)
    registry = DatabaseBackedRegistry()
    with pytest.raises(TenantBootstrapDeferred):
        await registry.bootstrap_current_tenant(db)

    monkeypatch.setattr(agents, "get_agent_registry", lambda: registry)
    with pytest.raises(TenantBootstrapDeferred):
        await agents._catalog(object(), include_unavailable=False)


class _ReadyRegistry:
    async def ensure_tenant_ready(self) -> None:
        return None

    def cached_performance_stats(self, _agent_id: str):
        return None


async def test_listing_reports_database_failure_as_registry_unavailable(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)

    async def pool_exhausted(**_kwargs):
        raise PoolTimeout("QueuePool limit reached")

    monkeypatch.setattr(db, "list_agents", pool_exhausted)
    with pytest.raises(AgentRegistryUnavailable) as raised:
        await catalog.list_agent_catalog(_ReadyRegistry())
    assert raised.value.operation == "list_active_agents"
    assert isinstance(raised.value.__cause__, PoolTimeout)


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


def _record_skip_metrics(monkeypatch) -> list[list[str]]:
    tags: list[list[str]] = []
    monkeypatch.setattr(
        catalog,
        "safe_increment",
        lambda metric, **kwargs: tags.append(kwargs["tags"]) if metric == "agent_catalog.listing.row_skipped" else None,
    )
    return tags


async def test_a_system_agent_this_release_does_not_register_is_skipped_as_release_skew(monkeypatch, caplog):
    """A row another release seeded (rolling deploy) or a reverted agent left is not an ERROR per listing."""
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    db.rows = [
        AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True),
        AgentConfig(id="newer", name="AgentOfANewerRelease", is_system_agent=True),
    ]
    tags = _record_skip_metrics(monkeypatch)

    listed = await catalog.list_agent_catalog(_ReadyRegistry())

    assert [entry.name for entry, _payload in listed] == ["MainAgent"]
    assert tags == [["reason:system_agent_not_in_release"]]
    skipped = [record for record in caplog.records if "AgentOfANewerRelease" in record.getMessage()]
    assert [record.levelname for record in skipped] == ["WARNING"]
    assert "(newer)" in skipped[0].getMessage()
    assert not [record for record in caplog.records if record.levelname == "ERROR"]


async def test_a_malformed_tool_assignment_is_skipped_as_an_error_naming_the_agent_and_cause(monkeypatch, caplog):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    db.rows = [
        AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True),
        AgentConfig(id="broken", name="custom_broken", is_system_agent=False),
    ]
    db.tool_rows_by_agent["broken"] = [
        {"name": "stored-tool-name-do-not-log", "source": "custom", "assignment_valid": False, "catalog_valid": True}
    ]
    tags = _record_skip_metrics(monkeypatch)

    listed = await catalog.list_agent_catalog(_ReadyRegistry())

    assert [entry.name for entry, _payload in listed] == ["MainAgent"]
    assert tags == [["reason:malformed_tool_authority_metadata"]]
    errors = [record.getMessage() for record in caplog.records if record.levelname == "ERROR"]
    assert errors == ["Skipping agent 'broken' ('custom_broken') in /agents listing: malformed_tool_authority_metadata"]
    assert "stored-tool-name-do-not-log" not in caplog.text


async def test_a_malformed_sub_agent_approval_setting_is_named_without_its_value(monkeypatch, caplog):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    db.rows = [
        AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True),
        AgentConfig(
            id="approval", name="custom_approval", is_system_agent=False, metadata={"require_approval": "secret-ish"}
        ),
    ]
    tags = _record_skip_metrics(monkeypatch)

    listed = await catalog.list_agent_catalog(_ReadyRegistry())

    assert [entry.name for entry, _payload in listed] == ["MainAgent"]
    assert tags == [["reason:invalid_sub_agent_approval_setting"]]
    assert "invalid_sub_agent_approval_setting" in caplog.text
    assert "secret-ish" not in caplog.text


async def test_sub_agent_entries_keep_the_keys_of_a_loaded_sub_agent(monkeypatch):
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    helper = AgentConfig(id="helper", name="custom_helper", description="Researches accounts", is_system_agent=False)
    db.rows = [AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True), helper]

    payloads = {entry.name: payload for entry, payload in await catalog.list_agent_catalog(_ReadyRegistry())}

    loaded = SubAgent(config=helper, llm_service=None).to_dict()
    endpoint_keys = {"editable", "default_for_new_agent", "agents", "resolved_llm_config"}
    for payload in payloads.values():
        assert set(payload) - {"parent_ids"} | endpoint_keys == set(AgentSummary.model_fields)
    assert payloads["custom_helper"]["role"] == "sub_agent"
    assert payloads["custom_helper"]["source"] == "custom"
    assert payloads["custom_helper"]["available"] is True
    assert payloads["custom_helper"]["tool_definition"] == loaded["tool_definition"]
    assert payloads["custom_helper"]["tool_definition"]["function"]["parameters"]["required"] == ["message"]
    assert payloads["MainAgent"]["tool_definition"] is None

    # The projection hands out copies; a caller mutating one must not poison the next read.
    payloads["custom_helper"]["tool_definition"]["function"]["parameters"].clear()
    again = {entry.name: payload for entry, payload in await catalog.list_agent_catalog(_ReadyRegistry())}
    assert again["custom_helper"]["tool_definition"] == loaded["tool_definition"]


async def test_system_agent_metadata_is_not_validated_as_user_approval_policy(monkeypatch):
    monkeypatch.setattr("agentflow_core.agents.catalog.AgentDefinitionStore", lambda db: db)
    db, _bootstraps = _wire_unconverged_tenant(monkeypatch)
    main = AgentConfig(id=MAIN_ID, name="MainAgent", is_system_agent=True, metadata={"require_approval": "yes"})
    db.rows = [main]

    async def get_agent(_agent_id, **_kwargs):
        return main

    monkeypatch.setattr(db, "get_agent", get_agent, raising=False)
    # The execution build never read require_approval from a system agent's
    # metadata, so the row neither hides the agent nor fails its lookup.
    assert (await catalog.get_active_agent_catalog_entry(MAIN_ID, session=object())).config.id == MAIN_ID
    assert [entry.name for entry, _payload in await catalog.list_agent_catalog(_ReadyRegistry())] == ["MainAgent"]


async def test_settings_identity_lookup_keeps_the_registry_error_contract(monkeypatch):
    """The settings read routes resolve their agent through this entry lookup."""
    monkeypatch.setattr("agentflow_core.agents.catalog.AgentDefinitionStore", lambda db: db)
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
        async with agent_catalog_service.agent_metadata_read_session(
            SimpleNamespace(async_session_factory=factory), agent_id=MAIN_ID
        ):
            raise PoolTimeout("Database read timed out")
    assert (raised.value.operation, raised.value.agent_id) == ("get_agent_by_id", MAIN_ID)
    assert isinstance(raised.value.__cause__, PoolTimeout)
    assert closed == [True]


async def test_expected_metadata_lookup_refusals_remain_domain_errors(monkeypatch):
    monkeypatch.setattr("agentflow_core.agents.catalog.AgentDefinitionStore", lambda db: db)
    from unittest.mock import AsyncMock

    from agentflow_core.domain_errors import DomainOperationError

    database = AsyncMock(return_value=SimpleNamespace(get_agent=AsyncMock(return_value=None)))
    monkeypatch.setattr(catalog, "get_database", database)
    with pytest.raises(DomainOperationError) as invalid:
        await catalog.get_active_agent_catalog_entry(" ")
    assert (invalid.value.reason, str(invalid.value)) == ("invalid_request", "Agent ID is required")
    database.assert_not_awaited()
    with pytest.raises(DomainOperationError) as missing:
        await catalog.get_active_agent_catalog_entry(MAIN_ID)
    assert (missing.value.reason, str(missing.value)) == ("not_found", f"Agent with ID '{MAIN_ID}' not found")

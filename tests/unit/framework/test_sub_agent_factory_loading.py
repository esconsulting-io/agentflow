"""Tests for database-backed sub-agent loading."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.agents.agent_build_snapshot import AgentBuildSnapshot
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.app.endpoints import agents
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog.agent_relationship_authority_service import get_active_sub_agent_relationships
from agentflow_core.catalog.agent_tool_assignment_service import ActiveAgentToolAssignments
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.decorators.sub_agent import sub_agent
from agentflow_core.integrations.availability import (
    clear_integration_availability_resolvers,
    register_integration_availability_resolver,
)
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.provider_catalog.availability_types import IntegrationAvailability


@pytest.fixture(autouse=True)
def _canonical_assignment_reader(monkeypatch):
    async def _get_active_agent_tool_assignments(db, agent_ids=None):
        requested_ids = set(agent_ids) if agent_ids is not None else set(db.agents)
        return {
            agent_id: ActiveAgentToolAssignments(
                agent_id=agent_id,
                agent_name=agent.name,
                tool_fingerprints=tuple(
                    (tool_name, "")
                    for tool_name in sorted(
                        tool_name for tool_name, active in db.session.tool_states.get(agent_id, {}).items() if active
                    )
                ),
            )
            for agent_id, agent in db.agents.items()
            if agent_id in requested_ids and agent.is_active
        }

    async def snapshot(db, _root_id, **_kwargs):
        ids = list(db.agents)
        return AgentBuildSnapshot(
            configs=db.agents,
            assignments=await _get_active_agent_tool_assignments(db, ids),
            relationships=await get_active_sub_agent_relationships(db, ids),
            knowledge_bases={agent_id: await db.get_knowledge_bases(agent_id) for agent_id in ids},
            tools={
                name: SimpleNamespace(id=f"catalog-{name}")
                for states in db.session.tool_states.values()
                for name, active in states.items()
                if active
            },
            catalog_policies={agent_id: [] for agent_id in ids},
            assignment_policies={agent_id: await db.get_agent_tool_configs(agent_id) for agent_id in ids},
        )

    monkeypatch.setattr("agentflow_core.agents.agent_factory.load_agent_build_snapshot", snapshot)


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None):
        self._rows = rows or []

    def fetchall(self):
        return self._rows


class _FakeSession:
    def __init__(
        self,
        relationships: dict[str, list[str]],
        tool_states: dict[str, dict[str, bool]] | None = None,
        child_names: dict[str, str] | None = None,
    ):
        self.relationships = relationships
        self.tool_states = tool_states or {}
        self.child_names = child_names or {}
        self.params_seen: list[dict[str, Any]] = []
        self.sql_seen: list[str] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None):
        self.sql_seen.append(str(statement))
        self.params_seen.append(params or {})
        sql = str(statement)
        if "FROM agent_tools" in sql:
            agent_id = params["agent_id"]
            rows = [(tool_name,) for tool_name, is_active in self.tool_states.get(agent_id, {}).items() if is_active]
            return _Result(rows=rows)
        if "FROM agent_subagents" in sql:
            parent_ids = params["parent_ids"]
            return _Result(
                rows=[
                    (parent_id, child_id, self.child_names.get(child_id, child_id), {}, "v1", {})
                    for parent_id in parent_ids
                    for child_id in self.relationships.get(parent_id, [])
                ]
            )
        return _Result(rows=[])


class _SessionContext:
    def __init__(self, session: _FakeSession):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeDB:
    def __init__(self):
        self.agents = {
            "parent": AgentConfig(
                id="parent",
                name="Parent",
                is_system_agent=False,
                metadata={},
            ),
            "child": AgentConfig(
                id="child",
                name="Child",
                is_system_agent=False,
                metadata={},
            ),
        }
        self.knowledge_bases: dict[str, list[str]] = {}
        self.session = _FakeSession(relationships={"parent": ["child"], "child": []})

    def async_session_factory(self):
        return _SessionContext(self.session)

    async def get_agent(self, agent_id: str):
        return self.agents.get(agent_id)

    async def get_agent_tool_configs(self, agent_id: str):
        return {}

    async def get_knowledge_bases(self, agent_id: str):
        return self.knowledge_bases.get(agent_id, [])


async def test_user_created_agent_loads_child_sub_agents_and_reuses_eager_instance(monkeypatch):
    db = _FakeDB()

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    parent = await AgentFactory.create_from_db("parent")

    assert parent.list_sub_agent_ids() == ["child"]
    assert parent.list_sub_agents() == ["Child"]

    eager_child = parent.tool_manager.get_tool_by_id("child")
    lazy_child = await parent.get_sub_agent("child")

    assert eager_child is not None
    assert lazy_child is eager_child
    assert lazy_child._db_agent_id == "child"
    assert any(
        "child.archived_at IS NULL" in sql and "parent.archived_at IS NULL" in sql for sql in db.session.sql_seen
    )


async def test_main_agent_registers_ui_created_sub_agent_as_callable_tool(monkeypatch):
    db = _FakeDB()
    db.agents["parent"] = AgentConfig(
        id="parent",
        name=MAIN_AGENT_NAME,
        is_system_agent=True,
        metadata={},
    )
    db.agents["child"] = AgentConfig(
        id="child",
        name="UI Research Helper",
        is_system_agent=False,
        metadata={},
    )

    async def _get_database():
        return db

    async def _get_effective_tools_for_agent(*_args, **_kwargs):
        return []

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)
    monkeypatch.setattr(tenant_tools, "get_effective_tools_for_agent", _get_effective_tools_for_agent)

    parent = await AgentFactory.create_from_db("parent")

    assert parent.list_sub_agent_ids() == ["child"]
    assert parent.list_sub_agents() == ["UI Research Helper"]
    child_tool = parent.tool_manager.get_tool_by_id("child")
    assert child_tool is not None
    assert parent.tool_manager.get_tool("UI Research Helper") is child_tool

    provider_tool_names = {
        definition["function"]["name"]
        for definition in parent._resolve_selected_tool_definitions(None)
        if definition.get("type") == "function"
    }
    assert parent.tool_manager._llm_tool_alias_for_tool(child_tool) in provider_tool_names


@pytest.mark.parametrize("require_approval", [True, False])
async def test_user_created_sub_agent_metadata_approval_is_reported_and_enforced(monkeypatch, require_approval):
    """The sub-agent panel reports exactly what a delegation to that child enforces.

    A PUT of ``require_approval`` writes ``agents.extra_metadata`` for a
    user-created sub-agent, so the stored value must reach both the dispatch
    seam (``ToolManager.get_effective_approval_config``) and the sub-agent API.
    """
    db = _FakeDB()
    db.agents["child"] = AgentConfig(
        id="child",
        name="Child",
        is_system_agent=False,
        metadata={"require_approval": require_approval},
    )

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    parent = await AgentFactory.create_from_db("parent")
    child = parent.tool_manager.get_tool_by_id("child")
    assert child is not None

    effective = parent.tool_manager.get_effective_approval_config("Child")
    if require_approval:
        assert effective is not None
        assert effective.enabled is True
        assert effective.timeout_seconds is None
    else:
        assert effective is None

    assert agents._requires_delegation_approval(db.agents["child"]) is require_approval


@pytest.mark.parametrize(
    ("decorator_default", "stored_metadata", "expected"),
    [
        # No tenant row value: the decorator default is what dispatch enforces.
        (True, {}, True),
        (False, {}, False),
        # A tenant PATCH wins in both directions, decorator default included.
        (True, {"require_approval": False}, False),
        (False, {"require_approval": True}, True),
    ],
)
async def test_system_sub_agent_approval_override_is_reported_and_enforced(
    monkeypatch, decorator_default, stored_metadata, expected
):
    """Requires approval is a tenant setting for a code-defined sub-agent too.

    ``@sub_agent(require_approval=...)`` supplies only the default;
    ``agents.extra_metadata.require_approval`` (what the PATCH writes) is the
    tenant override. Whatever the API reports is what a delegation to that child
    enforces.
    """

    @sub_agent(name="ApprovalGateSubAgent", parents=["Parent"], require_approval=decorator_default, icon="cpu_chip")
    class ApprovalGateSubAgent(SubAgent):
        """Sub-agent whose delegation approval is tenant-configurable."""

    db = _FakeDB()
    db.agents["child"] = AgentConfig(
        id="child",
        name="ApprovalGateSubAgent",
        is_system_agent=True,
        metadata=stored_metadata,
    )
    db.session.child_names["child"] = "ApprovalGateSubAgent"

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    original_implementations = AgentFactory.list_implementations()
    AgentFactory.register_implementation("ApprovalGateSubAgent", ApprovalGateSubAgent)
    try:
        parent = await AgentFactory.create_from_db("parent")

        effective = parent.tool_manager.get_effective_approval_config("ApprovalGateSubAgent")
        if expected:
            assert effective is not None
            assert effective.enabled is True
        else:
            assert effective is None

        assert agents._requires_delegation_approval(db.agents["child"]) is expected
    finally:
        AgentFactory.clear_registrations_for_testing()
        for name, implementation in original_implementations.items():
            AgentFactory.register_implementation(name, implementation)


async def test_system_sub_agent_approval_override_keeps_the_decorator_timeout(monkeypatch):
    """Re-enabling approval keeps the decorator's timeout terms, not a bare default."""

    @sub_agent(
        name="ApprovalTimeoutSubAgent",
        parents=["Parent"],
        require_approval={"enabled": False, "timeout_seconds": 120},
        icon="cpu_chip",
    )
    class ApprovalTimeoutSubAgent(SubAgent):
        """Sub-agent with an explicit approval timeout."""

    db = _FakeDB()
    db.agents["child"] = AgentConfig(
        id="child",
        name="ApprovalTimeoutSubAgent",
        is_system_agent=True,
        metadata={"require_approval": True},
    )
    db.session.child_names["child"] = "ApprovalTimeoutSubAgent"

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    original_implementations = AgentFactory.list_implementations()
    AgentFactory.register_implementation("ApprovalTimeoutSubAgent", ApprovalTimeoutSubAgent)
    try:
        parent = await AgentFactory.create_from_db("parent")

        effective = parent.tool_manager.get_effective_approval_config("ApprovalTimeoutSubAgent")
        assert effective is not None
        assert effective.enabled is True
        assert effective.timeout_seconds == 120
    finally:
        AgentFactory.clear_registrations_for_testing()
        for name, implementation in original_implementations.items():
            AgentFactory.register_implementation(name, implementation)


async def test_user_created_agent_loads_only_active_persisted_tool_assignments(monkeypatch):
    from agentflow_core.tools.registry import tool_registry
    from agentflow_core.tools.tool import Tool

    db = _FakeDB()
    db.agents["tool_parent"] = AgentConfig(
        id="tool_parent",
        name="ToolParent",
        is_system_agent=False,
        metadata={},
    )
    db.session = _FakeSession(
        relationships={"tool_parent": []},
        tool_states={"tool_parent": {"enabled_tool": True, "disabled_tool": False}},
    )
    tools = {
        "enabled_tool": Tool(name="enabled_tool", description="Enabled", func=lambda: {"ok": True}),
        "disabled_tool": Tool(name="disabled_tool", description="Disabled", func=lambda: {"ok": True}),
        "missing_row_tool": Tool(name="missing_row_tool", description="Missing row", func=lambda: {"ok": True}),
    }

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)
    monkeypatch.setattr(tool_registry, "get_tool", lambda name: tools.get(name))

    parent = await AgentFactory.create_from_db("tool_parent")

    assert parent.tool_manager.get_tool_by_id("catalog-enabled_tool") is parent.tool_manager.get_tool("enabled_tool")
    assert parent.tool_manager.get_tool("enabled_tool") is not None
    assert parent.tool_manager.get_tool("disabled_tool") is None
    assert parent.tool_manager.get_tool("missing_row_tool") is None
    assert parent.tool_manager.get_tool("reflection") is None


async def test_user_created_agent_loads_assigned_knowledge_bases(monkeypatch):
    db = _FakeDB()
    db.session = _FakeSession(relationships={"child": []})
    db.knowledge_bases["child"] = ["kb-account-research", "kb-product-docs"]

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    child = await AgentFactory.create_from_db("child")

    assert child._registered_knowledge_bases == ["kb-account-research", "kb-product-docs"]


async def test_user_created_agent_fails_when_knowledge_base_assignments_cannot_load(monkeypatch):
    db = _FakeDB()

    async def _get_database():
        return db

    async def fail_knowledge_base_lookup(_agent_id: str):
        raise ConnectionError("knowledge base assignment lookup failed")

    db.get_knowledge_bases = fail_knowledge_base_lookup
    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    with pytest.raises(ConnectionError, match="knowledge base assignment lookup failed"):
        await AgentFactory.create_from_db("child")


async def test_failed_sub_agent_load_aborts_parent_graph(monkeypatch):
    db = _FakeDB()
    db.agents["good_child"] = AgentConfig(
        id="good_child",
        name="GoodChild",
        is_system_agent=False,
        metadata={},
    )
    db.agents["bad_child"] = AgentConfig(
        id="bad_child",
        name="BadChild",
        is_system_agent=False,
        metadata={},
    )
    db.session = _FakeSession(
        relationships={
            "parent": ["good_child", "bad_child"],
            "good_child": [],
            "bad_child": [],
        }
    )

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    original_create_from_db = AgentFactory.create_from_db

    async def _patched_create_from_db(agent_id: str, *args, **kwargs):
        if agent_id == "bad_child":
            raise RuntimeError("simulated load failure")
        return await original_create_from_db(agent_id, *args, **kwargs)

    monkeypatch.setattr(AgentFactory, "create_from_db", staticmethod(_patched_create_from_db))

    with pytest.raises(RuntimeError, match="simulated load failure"):
        await original_create_from_db("parent")


async def test_manifest_bound_sub_agent_stays_registered_until_integration_gating_enabled(monkeypatch):
    monkeypatch.setattr(
        "agentflow_core.agents.agent_factory.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED",
        False,
    )

    rows = [("slack_child", "SlackAgent")]

    async def unexpected_availability_check(*args, **kwargs):
        raise AssertionError("integration availability should not be checked before rollout is enabled")

    monkeypatch.setattr(
        "agentflow_core.integrations.availability.agent_available_for_integrations",
        unexpected_availability_check,
    )

    result = await AgentFactory._filter_available_sub_agents(SimpleNamespace(name="MainAgent"), rows)

    assert result == rows


@pytest.mark.parametrize("configured", [False, True], ids=["unavailable", "available"])
async def test_manifest_bound_sub_agent_registration_follows_integration_availability(monkeypatch, configured):
    monkeypatch.setattr(
        "agentflow_core.agents.agent_factory.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED",
        True,
    )
    db = _FakeDB()
    db.agents["parent"] = AgentConfig(
        id="parent",
        name="MainAgent",
        is_system_agent=False,
        metadata={},
    )
    db.agents["slack_child"] = AgentConfig(
        id="slack_child",
        name="SlackAgent",
        is_system_agent=False,
        metadata={},
    )
    db.session = _FakeSession(
        relationships={"parent": ["slack_child"], "slack_child": []},
        child_names={"slack_child": "SlackAgent"},
    )

    async def _get_database():
        return db

    async def slack_availability(_tenant_id: str | None) -> IntegrationAvailability:
        return IntegrationAvailability(
            integration_id="slack_agent",
            configured=configured,
            source="shared" if configured else "none",
            status="configured" if configured else "unconfigured",
            reason="Slack is available." if configured else "Slack is not configured.",
        )

    clear_integration_availability_resolvers()
    register_integration_availability_resolver("slack_agent", slack_availability)
    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    try:
        parent = await AgentFactory.create_from_db("parent")
    finally:
        clear_integration_availability_resolvers()

    slack_agent = parent.tool_manager.get_tool_by_id("slack_child")
    if configured:
        assert slack_agent is not None
        assert await parent.get_sub_agent("slack_child") is slack_agent
    else:
        assert slack_agent is None
    assert parent.list_sub_agent_ids() == (["slack_child"] if configured else [])


async def test_name_colliding_sub_agent_aborts_parent_graph(monkeypatch):
    db = _FakeDB()
    db.agents["child_one"] = AgentConfig(
        id="child_one",
        name="DupName",
        is_system_agent=False,
        metadata={},
    )
    db.agents["child_two"] = AgentConfig(
        id="child_two",
        name="DupName",
        is_system_agent=False,
        metadata={},
    )
    db.session = _FakeSession(
        relationships={
            "parent": ["child_one", "child_two"],
            "child_one": [],
            "child_two": [],
        }
    )

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    with pytest.raises(ValueError, match="Name 'DupName' is already registered"):
        await AgentFactory.create_from_db("parent")


async def test_shared_sub_agent_built_once_per_tree(monkeypatch):
    """A sub-agent reachable through multiple parents in one build tree
    (a diamond: P -> A -> C and P -> B -> C) is constructed once, not once
    per parent — the per-tree build cache deduplicates it.
    """
    db = _FakeDB()
    for agent_id, name in (("a", "A"), ("b", "B"), ("c", "C")):
        db.agents[agent_id] = AgentConfig(
            id=agent_id,
            name=name,
            is_system_agent=False,
            metadata={},
        )
    db.session = _FakeSession(
        relationships={
            "parent": ["a", "b"],
            "a": ["c"],
            "b": ["c"],
            "c": [],
        }
    )

    async def _get_database():
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _get_database)

    build_counts: dict[str, int] = {}

    class _CountingSubAgent(SubAgent):
        # User-created agents are constructed as the factory's ``SubAgent``;
        # ``create_from_db`` may be *called* many times per id but must only
        # let one construction through per id per tree.
        def __init__(self, config: AgentConfig, **kwargs: Any) -> None:
            build_counts[config.id] = build_counts.get(config.id, 0) + 1
            super().__init__(config=config, **kwargs)

    monkeypatch.setattr("agentflow_core.agents.SubAgent", _CountingSubAgent)

    parent = await AgentFactory.create_from_db("parent")

    # C is shared by A and B but must only be constructed a single time.
    assert build_counts["c"] == 1, f"shared sub-agent rebuilt {build_counts['c']}x (expected 1)"

    sub_a = parent.tool_manager.get_tool_by_id("a")
    sub_b = parent.tool_manager.get_tool_by_id("b")
    assert sub_a is not None and sub_b is not None
    # Both parents reference the very same C instance.
    c_via_a = await sub_a.get_sub_agent("c")
    c_via_b = await sub_b.get_sub_agent("c")
    assert c_via_a is c_via_b


async def test_cancelled_waiter_does_not_cancel_shared_build_task(monkeypatch):
    """Cancelling one waiter must not cancel the per-tree task shared by others."""
    started = asyncio.Event()
    release = asyncio.Event()
    db = _FakeDB()
    db.agents["shared"] = AgentConfig(id="shared", name="Shared", is_system_agent=False, metadata={})
    db.session = _FakeSession(relationships={"shared": []})
    database_reads = 0

    async def _slow_get_database():
        # Every build starts by acquiring the database; hold the shared build there.
        nonlocal database_reads
        database_reads += 1
        started.set()
        await release.wait()
        return db

    monkeypatch.setattr("agentflow_core.agents.agent_factory.get_database", _slow_get_database)

    build_cache = {}
    first = asyncio.create_task(AgentFactory.create_from_db("shared", _build_cache=build_cache))
    await started.wait()

    shared_task = build_cache["shared"]
    second = asyncio.create_task(AgentFactory.create_from_db("shared", _build_cache=build_cache))
    await asyncio.sleep(0)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    assert not shared_task.cancelled()
    release.set()
    built_agent = await second
    assert built_agent is shared_task.result()
    assert built_agent._db_agent_id == "shared"
    assert database_reads == 1

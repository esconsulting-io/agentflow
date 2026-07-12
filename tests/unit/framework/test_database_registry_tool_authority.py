"""DB-authoritative tool snapshots for cached root/sub-agent runtimes."""

from collections import OrderedDict
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.agent import Agent
from framework.agents.agent_factory import AgentFactory
from framework.agents.database_registry import (
    DatabaseBackedRegistry,
    _cached_agent_integration_availability_is_current,
)
from framework.agents.sub_agent import SubAgent
from framework.services.agent_relationship_authority_service import ActiveSubAgentRelationship
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments

pytestmark = pytest.mark.unit


class _FakeSession:
    async def __aenter__(self) -> "_FakeSession":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _FakeDb:
    """Cache-validation shares one session; the authority reads are patched, so
    this only has to satisfy ``session_scope``'s session acquisition."""

    def async_session_factory(self) -> _FakeSession:
        return _FakeSession()


def _fake_db() -> _FakeDb:
    return _FakeDb()


def _fingerprints(tool_names: set[str], version: str = "v1") -> tuple[tuple[str, str], ...]:
    return tuple((name, f"{name}:{version}") for name in sorted(tool_names))


def _agent(name: str, agent_id: str, tool_names: set[str], *, version: str = "v1") -> Agent:
    agent = Agent(name=name, description=name)
    agent._db_agent_id = agent_id
    agent._active_agent_updated_at = "agent-v1"
    agent._active_tool_assignment_names = frozenset(tool_names)
    agent._active_tool_policy_fingerprints = dict(_fingerprints(tool_names, version))
    agent._active_sub_agent_fingerprints = {}
    return agent


def _sub_agent(name: str, agent_id: str, tool_names: set[str]) -> SubAgent:
    agent = SubAgent(name=name, description=name)
    agent._db_agent_id = agent_id
    agent._active_agent_updated_at = "agent-v1"
    agent._active_tool_assignment_names = frozenset(tool_names)
    agent._active_tool_policy_fingerprints = dict(_fingerprints(tool_names))
    agent._active_sub_agent_fingerprints = {}
    return agent


def _snapshot(
    agent_id: str,
    agent_name: str,
    *tool_names: str,
    version: str = "v1",
    agent_version: str = "agent-v1",
) -> ActiveAgentToolAssignments:
    names = set(tool_names)
    return ActiveAgentToolAssignments(
        agent_id=agent_id,
        agent_name=agent_name,
        tool_fingerprints=_fingerprints(names, version),
        agent_updated_at=agent_version,
    )


def _relationships(
    *,
    version: str = "v1",
    **children_by_parent: tuple[str, ...],
) -> dict[str, tuple[ActiveSubAgentRelationship, ...]]:
    return {
        parent_id: tuple(
            ActiveSubAgentRelationship(
                child_id=child_id,
                child_name=child_id,
                fingerprint=f"{child_id}:{version}",
            )
            for child_id in child_ids
        )
        for parent_id, child_ids in children_by_parent.items()
    }


def _warm(registry: DatabaseBackedRegistry, root: Agent) -> None:
    registry._cache["_default"] = OrderedDict({"root": root})
    registry._name_to_id_cache["_default"] = {"MainAgent": "root"}


@pytest.mark.asyncio
async def test_second_registry_rebuilds_after_global_disable_without_local_invalidation() -> None:
    first = DatabaseBackedRegistry()
    second = DatabaseBackedRegistry()
    _warm(first, _agent("MainAgent", "root", {"create_podcast_episode"}))
    _warm(second, _agent("MainAgent", "root", {"create_podcast_episode"}))
    rebuilt = _agent("MainAgent", "root", set())
    live = {"root": _snapshot("root", "MainAgent")}

    first._cache["_default"].clear()  # mutation landed on this replica
    with (
        patch.object(second, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("framework.agents.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)),
        patch(
            "framework.agents.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch("framework.agents.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)),
    ):
        result = await second.get_agent_by_id("root")

    assert result is rebuilt


@pytest.mark.asyncio
async def test_name_lookup_revalidates_cached_runtime_after_global_disable() -> None:
    registry = DatabaseBackedRegistry()
    _warm(registry, _agent("MainAgent", "root", {"create_podcast_episode"}))
    rebuilt = _agent("MainAgent", "root", set())
    live = {"root": _snapshot("root", "MainAgent")}

    with (
        patch.object(registry, "_ensure_tenant_initialized", AsyncMock()),
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("framework.agents.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)),
        patch(
            "framework.agents.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch("framework.agents.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)),
    ):
        result = await registry.get_agent_by_name("MainAgent")

    assert result is rebuilt


@pytest.mark.asyncio
async def test_cached_parent_rebuilds_when_embedded_child_assignment_changes() -> None:
    registry = DatabaseBackedRegistry()
    root = _agent("MainAgent", "root", set())
    child = _sub_agent("ResearchAgent", "child", {"search_web"})
    root.register_sub_agent(child)
    root._active_sub_agent_fingerprints = {"child": "child:v1"}
    _warm(registry, root)
    rebuilt = _agent("MainAgent", "root", set())
    live = {
        "root": _snapshot("root", "MainAgent"),
        "child": _snapshot("child", "ResearchAgent"),
    }

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("framework.agents.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)),
        patch(
            "framework.agents.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=("child",), child=())),
        ),
        patch("framework.agents.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


@pytest.mark.asyncio
async def test_second_registry_rebuilds_when_active_sub_agent_relationship_disappears() -> None:
    registry = DatabaseBackedRegistry()
    root = _agent("MainAgent", "root", set())
    child = _sub_agent("ResearchAgent", "child", {"search_web"})
    root.register_sub_agent(child)
    root._active_sub_agent_fingerprints = {"child": "child:v1"}
    _warm(registry, root)
    rebuilt = _agent("MainAgent", "root", set())
    live = {
        "root": _snapshot("root", "MainAgent"),
        "child": _snapshot("child", "ResearchAgent", "search_web"),
    }

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("framework.agents.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)),
        patch(
            "framework.agents.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=(), child=())),
        ),
        patch("framework.agents.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt
    assert result.list_sub_agent_ids() == []


@pytest.mark.asyncio
async def test_cached_parent_rebuilds_when_child_approval_policy_changes() -> None:
    registry = DatabaseBackedRegistry()
    root = _agent("MainAgent", "root", set())
    child = _sub_agent("ResearchAgent", "child", {"search_web"})
    root.register_sub_agent(child)
    root._active_sub_agent_fingerprints = {"child": "child:v1"}
    _warm(registry, root)
    rebuilt = _agent("MainAgent", "root", set())
    live = {
        "root": _snapshot("root", "MainAgent"),
        "child": _snapshot("child", "ResearchAgent", "search_web"),
    }

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("framework.agents.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)),
        patch(
            "framework.agents.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(version="v2", root=("child",), child=())),
        ),
        patch("framework.agents.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


@pytest.mark.asyncio
async def test_cached_runtime_rebuilds_when_tool_approval_policy_changes() -> None:
    registry = DatabaseBackedRegistry()
    _warm(registry, _agent("MainAgent", "root", {"send_email"}))
    rebuilt = _agent("MainAgent", "root", {"send_email"}, version="v2")
    live = {"root": _snapshot("root", "MainAgent", "send_email", version="v2")}

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("framework.agents.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)),
        patch(
            "framework.agents.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch("framework.agents.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


@pytest.mark.asyncio
async def test_cached_runtime_rebuilds_when_agent_configuration_changes() -> None:
    registry = DatabaseBackedRegistry()
    _warm(registry, _agent("MainAgent", "root", {"send_email"}))
    rebuilt = _agent("MainAgent", "root", {"send_email"})
    live = {"root": _snapshot("root", "MainAgent", "send_email", agent_version="agent-v2")}

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("framework.agents.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)),
        patch(
            "framework.agents.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch("framework.agents.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


@pytest.mark.asyncio
async def test_legacy_capability_assignment_does_not_force_perpetual_rebuild() -> None:
    registry = DatabaseBackedRegistry()
    cached = _agent("MainAgent", "root", {"search_web"})
    _warm(registry, cached)
    live = {"root": _snapshot("root", "MainAgent", "reflection", "search_web")}

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("framework.agents.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)),
        patch(
            "framework.agents.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch("framework.registry.tool_registry.is_capability_tool", side_effect=lambda name: name == "reflection"),
        patch("framework.agents.database_registry.AgentFactory.create_from_db", AsyncMock()) as create,
    ):
        result = await registry.get_agent_by_id("root")

    assert result is cached
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_cached_runtime_rebuilds_when_required_tool_integration_disappears() -> None:
    cached = _agent("MainAgent", "root", {"send_email"})
    cached._integration_dependent_tool_names = frozenset({"send_email"})
    cached._active_available_tool_names = frozenset({"send_email"})
    live = _snapshot("root", "MainAgent", "send_email")

    with (
        patch("framework.agents.database_registry.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True),
        patch.object(AgentFactory, "_resolve_assignment_tools", AsyncMock(return_value=[])),
        patch.object(AgentFactory, "_filter_available_sub_agents", AsyncMock(return_value=[])),
    ):
        assert not await _cached_agent_integration_availability_is_current(cached, live, ())


@pytest.mark.asyncio
async def test_cached_runtime_rebuilds_when_required_child_integration_disappears() -> None:
    cached = _agent("MainAgent", "root", set())
    cached._active_sub_agent_fingerprints = {"child": "child:v1"}
    cached._active_available_sub_agent_ids = frozenset({"child"})
    live = _snapshot("root", "MainAgent")
    relationships = _relationships(root=("child",))["root"]

    with (
        patch("framework.agents.database_registry.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True),
        patch.object(AgentFactory, "_filter_available_sub_agents", AsyncMock(return_value=[])),
    ):
        assert not await _cached_agent_integration_availability_is_current(cached, live, relationships)

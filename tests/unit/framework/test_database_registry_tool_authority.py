"""DB-authoritative tool snapshots for cached root/sub-agent runtimes."""

import asyncio
from collections import OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.agent_registry_errors import AgentRegistryUnavailable
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.sub_agent import SubAgent
from agentflow_core.bootstrap.database_registry import (
    DatabaseBackedRegistry,
    _cached_agent_integration_availability_is_current,
)
from agentflow_core.catalog.agent_relationship_authority_service import ActiveSubAgentRelationship
from agentflow_core.catalog.agent_tool_assignment_service import ActiveAgentToolAssignments
from agentflow_core.extensions import register_catalog_exposure_policy
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.integrations.dependency_metadata import ToolIntegrationDependency


@pytest.fixture(autouse=True)
def bound_registry_tenant():
    from agentflow_core.database.connection import get_current_tenant, set_current_tenant

    previous = get_current_tenant()
    set_current_tenant("registry-authority")
    yield
    set_current_tenant(previous)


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
    registry._cache["registry-authority"] = OrderedDict({"root": root})
    registry._name_to_id_cache["registry-authority"] = {"MainAgent": "root"}


@pytest.mark.parametrize("invalidation_agent_id", ["root", None])
async def test_cache_invalidation_during_authority_validation_rebuilds_agent(
    invalidation_agent_id: str | None,
) -> None:
    registry = DatabaseBackedRegistry()
    cached = _agent("MainAgent", "root", {"current-tool"})
    rebuilt = _agent("MainAgent", "root", {"current-tool"})
    _warm(registry, cached)
    validation_started = asyncio.Event()
    release_validation = asyncio.Event()

    async def load_tools(_db, requested_ids, *, session=None):  # noqa: ARG001
        validation_started.set()
        await release_validation.wait()
        return {"root": _snapshot("root", "MainAgent", "current-tool")}

    with (
        patch.object(registry, "_ensure_tenant_initialized", AsyncMock()),
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", load_tools),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ) as build,
    ):
        lookup = asyncio.create_task(registry.get_agent_by_id("root"))
        await validation_started.wait()
        await registry.invalidate_cache(invalidation_agent_id)
        release_validation.set()
        result = await lookup

    assert result is rebuilt
    assert registry._cache["registry-authority"]["root"] is rebuilt
    build.assert_awaited_once_with("root", llm_service=None)


async def test_tenant_cache_invalidation_during_agent_build_does_not_retain_agent() -> None:
    registry = DatabaseBackedRegistry()
    built = _agent("MainAgent", "root", {"current-tool"})
    build_started = asyncio.Event()
    release_build = asyncio.Event()

    async def build_agent(_agent_id, *, llm_service=None, **_kwargs):  # noqa: ARG001
        build_started.set()
        await release_build.wait()
        return built

    with (
        patch.object(registry, "_ensure_tenant_initialized", AsyncMock()),
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", build_agent),
    ):
        lookup = asyncio.create_task(registry.get_agent_by_id("root"))
        await build_started.wait()
        await registry.invalidate_cache()
        release_build.set()
        result = await lookup

    assert result is built
    assert registry._cache.get("registry-authority", {}).get("root") is None


async def test_batch_cache_hits_share_set_wide_authority_reads_for_n_agents() -> None:
    registry = DatabaseBackedRegistry()
    agent_ids = [f"agent-{index}" for index in range(4)]
    cached_agents = {
        agent_id: _agent(f"Agent{index}", agent_id, {f"tool-{index}"}) for index, agent_id in enumerate(agent_ids)
    }
    child = _sub_agent("ChildAgent", "child-agent", {"child-tool"})
    cached_agents[agent_ids[0]].register_sub_agent(child)
    cached_agents[agent_ids[0]]._active_sub_agent_fingerprints = {"child-agent": "child-agent:v1"}
    cached_agents[agent_ids[0]]._active_available_sub_agent_ids = frozenset({"child-agent"})
    authority_agents = {**cached_agents, "child-agent": child}
    registry._cache["registry-authority"] = OrderedDict(cached_agents)
    registry._name_to_id_cache["registry-authority"] = {
        agent.name: agent_id for agent_id, agent in cached_agents.items()
    }
    tool_reads: list[set[str]] = []
    relationship_reads: list[set[str]] = []

    async def load_tools(_db, requested_ids, *, session=None):  # noqa: ARG001
        requested = set(requested_ids)
        tool_reads.append(requested)
        return {
            agent_id: _snapshot(
                agent_id,
                authority_agents[agent_id].name,
                *sorted(authority_agents[agent_id]._active_tool_assignment_names),
            )
            for agent_id in authority_agents
            if agent_id in requested
        }

    async def load_relationships(_db, requested_ids, *, session=None):  # noqa: ARG001
        requested = set(requested_ids)
        relationship_reads.append(requested)
        relationships = dict.fromkeys(requested, ())
        if agent_ids[0] in requested:
            relationships[agent_ids[0]] = (
                ActiveSubAgentRelationship(
                    child_id="child-agent",
                    child_name="ChildAgent",
                    fingerprint="child-agent:v1",
                ),
            )
        return relationships

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", load_tools),
        patch("agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships", load_relationships),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db",
            AsyncMock(side_effect=AssertionError("current cache entries must not rebuild")),
        ),
    ):
        result = await registry.get_agents_by_id(agent_ids, include_tool_assignments=True)

    assert result.agents_by_id == cached_agents
    expected_tree_ids = {*agent_ids, "child-agent"}
    assert result.visible_tool_counts_by_agent_id == {
        agent_id: len(authority_agents[agent_id]._active_tool_assignment_names) for agent_id in expected_tree_ids
    }
    assert tool_reads == [expected_tree_ids]
    assert relationship_reads == [expected_tree_ids]


async def test_batch_cache_validation_rebuilds_only_the_stale_agent() -> None:
    registry = DatabaseBackedRegistry()
    current = _agent("CurrentAgent", "current", {"current-tool"})
    stale = _agent("StaleAgent", "stale", {"revoked-tool"})
    rebuilt = _agent("StaleAgent", "stale", set())
    registry._cache["registry-authority"] = OrderedDict({"current": current, "stale": stale})
    registry._name_to_id_cache["registry-authority"] = {"CurrentAgent": "current", "StaleAgent": "stale"}
    live = {
        "current": _snapshot("current", "CurrentAgent", "current-tool"),
        "stale": _snapshot("stale", "StaleAgent"),
    }

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments",
            AsyncMock(return_value=live),
        ) as load_tools,
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(current=(), stale=())),
        ) as load_relationships,
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db",
            AsyncMock(return_value=rebuilt),
        ) as rebuild_agent,
    ):
        result = await registry.get_agents_by_id(["current", "stale"], include_tool_assignments=True)

    assert result.agents_by_id == {"current": current, "stale": rebuilt}
    load_tools.assert_awaited_once()
    load_relationships.assert_awaited_once()
    rebuild_agent.assert_awaited_once_with("stale", llm_service=None)


async def test_batch_load_can_filter_active_relationship_children_before_construction() -> None:
    registry = DatabaseBackedRegistry()
    parent = _agent("ParentAgent", "parent", set())
    relationships = _relationships(parent=("child",), child=())

    with (
        patch.object(registry, "_ensure_tenant_initialized", AsyncMock()),
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=relationships),
        ) as load_relationships,
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_child_ids",
            AsyncMock(return_value={"child"}),
        ) as load_child_ids,
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments",
            AsyncMock(side_effect=AssertionError("cold filtered loads do not need an authority tool read")),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db",
            AsyncMock(return_value=parent),
        ) as build_agent,
    ):
        result = await registry.get_agents_by_id(
            ["parent", "child"],
            exclude_active_sub_agents=True,
        )

    assert result.agents_by_id == {"parent": parent}
    load_relationships.assert_awaited_once()
    load_child_ids.assert_awaited_once()
    build_agent.assert_awaited_once_with("parent", llm_service=None)


async def test_batch_authority_read_failure_is_registry_unavailable() -> None:
    registry = DatabaseBackedRegistry()

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(side_effect=RuntimeError("database unavailable")),
        ),
        pytest.raises(AgentRegistryUnavailable) as exc_info,
    ):
        await registry.get_agents_by_id(["parent"], exclude_active_sub_agents=True)

    assert exc_info.value.to_details() == {"tenant": "registry-authority", "operation": "get_agents_by_id"}


async def test_malformed_batch_relationship_falls_back_per_agent_and_preserves_child_filter() -> None:
    registry = DatabaseBackedRegistry()
    parent = _agent("ParentAgent", "parent", set())
    registry._cache["registry-authority"] = OrderedDict({"parent": parent})
    registry._name_to_id_cache["registry-authority"] = {"ParentAgent": "parent"}
    load_relationships = AsyncMock(
        side_effect=[
            ValueError("malformed child metadata"),
            _relationships(parent=()),
        ]
    )

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            load_relationships,
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_child_ids",
            AsyncMock(return_value={"child"}),
        ) as load_child_ids,
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments",
            AsyncMock(return_value={"parent": _snapshot("parent", "ParentAgent")}),
        ) as load_tools,
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db",
            AsyncMock(side_effect=AssertionError("the current parent must remain cached")),
        ),
    ):
        result = await registry.get_agents_by_id(
            ["parent", "child"],
            exclude_active_sub_agents=True,
        )

    assert result.agents_by_id == {"parent": parent}
    assert load_relationships.await_count == 2
    load_child_ids.assert_awaited_once()
    assert load_tools.await_count == 2


async def test_malformed_batch_tool_metadata_isolates_per_agent_failure() -> None:
    registry = DatabaseBackedRegistry()
    good = _agent("GoodAgent", "good", {"good-tool"})
    bad = _agent("BadAgent", "bad", {"bad-tool"})
    registry._cache["registry-authority"] = OrderedDict({"good": good, "bad": bad})
    registry._name_to_id_cache["registry-authority"] = {"GoodAgent": "good", "BadAgent": "bad"}
    tool_reads: list[set[str]] = []

    async def load_tools(_db, requested_ids, *, session=None):  # noqa: ARG001
        requested = set(requested_ids)
        tool_reads.append(requested)
        if len(requested) > 1 or requested == {"bad"}:
            raise ValueError("malformed tool metadata")
        return {"good": _snapshot("good", "GoodAgent", "good-tool")}

    async def load_relationships(_db, requested_ids, *, session=None):  # noqa: ARG001
        return dict.fromkeys(requested_ids, ())

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch("agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", load_tools),
        patch("agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships", load_relationships),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db",
            AsyncMock(side_effect=AssertionError("authority failures must not rebuild an unvalidated runtime")),
        ),
    ):
        result = await registry.get_agents_by_id(["good", "bad"], include_tool_assignments=True)

    assert result.agents_by_id == {"good": good}
    assert set(result.errors_by_id) == {"bad"}
    assert isinstance(result.errors_by_id["bad"], AgentRegistryUnavailable)
    assert result.visible_tool_counts_by_agent_id == {"good": 1}
    assert tool_reads[0] == {"good", "bad"}
    assert set(map(frozenset, tool_reads[1:])) == {frozenset({"good"}), frozenset({"bad"})}


async def test_batch_tool_counts_exclude_policy_hidden_tools() -> None:
    """The listing count is a client projection: policy-hidden tools stay assigned but uncounted."""
    registry = DatabaseBackedRegistry()
    agent = _agent("MainAgent", "main", {"visible_tool", "hidden_tool"})
    registry._cache["registry-authority"] = OrderedDict({"main": agent})
    registry._name_to_id_cache["registry-authority"] = {"MainAgent": "main"}

    async def load_tools(_db, requested_ids, *, session=None):  # noqa: ARG001
        return {"main": _snapshot("main", "MainAgent", "visible_tool", "hidden_tool")}

    async def load_relationships(_db, requested_ids, *, session=None):  # noqa: ARG001
        return dict.fromkeys(requested_ids, ())

    contributions = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.agent-listing", hidden_tools={"hidden_tool"})
        with (
            patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
            patch("agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", load_tools),
            patch("agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships", load_relationships),
        ):
            result = await registry.get_agents_by_id(["main"], include_tool_assignments=True)
    finally:
        extension_contribution_registry.restore(contributions)

    assert result.visible_tool_counts_by_agent_id == {"main": 1}
    assert agent._active_tool_assignment_names == frozenset({"visible_tool", "hidden_tool"})


async def test_second_registry_rebuilds_after_global_disable_without_local_invalidation() -> None:
    first = DatabaseBackedRegistry()
    second = DatabaseBackedRegistry()
    _warm(first, _agent("MainAgent", "root", {"create_podcast_episode"}))
    _warm(second, _agent("MainAgent", "root", {"create_podcast_episode"}))
    rebuilt = _agent("MainAgent", "root", set())
    live = {"root": _snapshot("root", "MainAgent")}

    first._cache["registry-authority"].clear()  # mutation landed on this replica
    with (
        patch.object(second, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ),
    ):
        result = await second.get_agent_by_id("root")

    assert result is rebuilt


async def test_name_lookup_revalidates_cached_runtime_after_global_disable() -> None:
    registry = DatabaseBackedRegistry()
    _warm(registry, _agent("MainAgent", "root", {"create_podcast_episode"}))
    rebuilt = _agent("MainAgent", "root", set())
    live = {"root": _snapshot("root", "MainAgent")}

    with (
        patch.object(registry, "_ensure_tenant_initialized", AsyncMock()),
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ),
    ):
        result = await registry.get_agent_by_name("MainAgent")

    assert result is rebuilt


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
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=("child",), child=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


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
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=(), child=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt
    assert result.list_sub_agent_ids() == []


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
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(version="v2", root=("child",), child=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


async def test_cached_runtime_rebuilds_when_tool_approval_policy_changes() -> None:
    registry = DatabaseBackedRegistry()
    _warm(registry, _agent("MainAgent", "root", {"send_email"}))
    rebuilt = _agent("MainAgent", "root", {"send_email"}, version="v2")
    live = {"root": _snapshot("root", "MainAgent", "send_email", version="v2")}

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


async def test_cached_runtime_rebuilds_when_agent_configuration_changes() -> None:
    registry = DatabaseBackedRegistry()
    _warm(registry, _agent("MainAgent", "root", {"send_email"}))
    rebuilt = _agent("MainAgent", "root", {"send_email"})
    live = {"root": _snapshot("root", "MainAgent", "send_email", agent_version="agent-v2")}

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


async def test_assignment_snapshots_do_not_special_case_internal_capability_names() -> None:
    registry = DatabaseBackedRegistry()
    cached = _agent("MainAgent", "root", {"search_web"})
    _warm(registry, cached)
    rebuilt = _agent("MainAgent", "root", {"planning", "search_web"})
    live = {"root": _snapshot("root", "MainAgent", "planning", "search_web")}

    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments", AsyncMock(return_value=live)
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.AgentFactory.create_from_db", AsyncMock(return_value=rebuilt)
        ),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is rebuilt


@pytest.mark.parametrize("persisted_count", [1, 70])
async def test_cold_assignment_resolution_batches_catalog_and_preserves_code_tool_precedence(
    monkeypatch: pytest.MonkeyPatch, persisted_count: int
) -> None:
    from agentflow_core.tools.tool import Tool
    from agentflow_core.tools.tool_service import ToolService

    code_tool = Tool(name="code_tool", description="Code implementation", func=lambda: None)
    code_row = SimpleNamespace(name=code_tool.name, id="tenant-catalog-id")
    names = [f"persisted_{index}" for index in range(persisted_count)]
    persisted = [SimpleNamespace(name=name, integration_dependencies=(), metadata={}) for name in names]
    load = AsyncMock(return_value=[code_row, *reversed(persisted)])
    monkeypatch.setattr(
        "agentflow_core.tools.assigned_catalog.tool_registry.get_tool",
        lambda name: code_tool if name == "code_tool" else None,
    )
    monkeypatch.setattr(ToolService, "list_tools_by_names", load)
    monkeypatch.setattr(
        ToolService, "get_tool_by_name", AsyncMock(side_effect=AssertionError("unbatched catalog read"))
    )
    monkeypatch.setattr("agentflow_core.tools.assigned_catalog.tool_runtime_from_data", lambda tool: tool)
    agent = _agent("ColdAgent", "cold", set(names))

    resolved = await AgentFactory._resolve_assignment_tools(agent, [names[0], "code_tool", *names[1:]])

    assert resolved[:1] + resolved[2:] == persisted
    assert isinstance(resolved[1], Tool) and resolved[1].id == code_row.id
    assert code_tool.id != code_row.id
    load.assert_awaited_once_with([names[0], "code_tool", *names[1:]])
    load.return_value = []
    with pytest.raises(ValueError, match="has no catalog tool"):
        await AgentFactory._resolve_assignment_tools(agent, ["missing_tool"])


@pytest.mark.parametrize("tool_count", [1, 70])
@pytest.mark.parametrize("availability_changed", [False, True])
@pytest.mark.parametrize("initially_available", [False, True])
async def test_warm_agent_rechecks_live_integrations_without_reloading_tool_catalog(
    monkeypatch: pytest.MonkeyPatch, tool_count: int, availability_changed: bool, initially_available: bool
) -> None:
    """A warm chat must not reopen one catalog transaction per assigned tool.

    Exercise actual construction and cache validation; only persisted catalog
    data, authority reads, and external integration availability are substitutes.
    Revoking the integration must still force reconstruction.
    """
    from agentflow_core.integrations import availability
    from agentflow_core.tools.tool_service import ToolService

    names = {f"persisted_tool_{index}" for index in range(tool_count)}
    tools = {
        name: SimpleNamespace(
            name=name,
            metadata={},
            integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
        )
        for name in names
    }
    catalog_read = AsyncMock(side_effect=lambda names: [tools[name] for name in names])
    integration_read = AsyncMock(return_value=SimpleNamespace(available=initially_available))
    monkeypatch.setattr(
        "agentflow_core.bootstrap.database_registry.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True
    )
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    monkeypatch.setattr("agentflow_core.tools.assigned_catalog.tool_registry.get_tool", lambda _name: None)
    monkeypatch.setattr(ToolService, "list_tools_by_names", catalog_read)
    monkeypatch.setattr("agentflow_core.tools.assigned_catalog.tool_runtime_from_data", lambda tool: tool)
    monkeypatch.setattr(availability, "get_integration_dependency_availability", integration_read)

    registry = DatabaseBackedRegistry()
    cached = _agent("MainAgent", "root", names)
    available_names = names if initially_available else set()
    resolved_tools = await AgentFactory._resolve_assignment_tools(cached, sorted(names))
    assert {tool.name for tool in resolved_tools} == available_names
    _warm(registry, cached)
    catalog_read.reset_mock()
    integration_read.reset_mock()
    integration_read.return_value = SimpleNamespace(available=initially_available != availability_changed)
    rebuilt = _agent("MainAgent", "root", names)
    with (
        patch.object(registry, "_require_database", AsyncMock(return_value=_fake_db())),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_agent_tool_assignments",
            AsyncMock(return_value={"root": _snapshot("root", "MainAgent", *names)}),
        ),
        patch(
            "agentflow_core.bootstrap.database_registry.get_active_sub_agent_relationships",
            AsyncMock(return_value=_relationships(root=())),
        ),
        patch.object(AgentFactory, "create_from_db", AsyncMock(return_value=rebuilt)),
    ):
        result = await registry.get_agent_by_id("root")

    assert result is (rebuilt if availability_changed else cached)
    assert catalog_read.await_count == 0
    assert integration_read.await_count == 1
    # Validation must not mutate a runtime another in-flight request can use.
    assert cached._active_available_tool_names == available_names


async def test_cached_runtime_rebuilds_when_required_child_integration_disappears() -> None:
    cached = _agent("MainAgent", "root", set())
    cached._active_sub_agent_fingerprints = {"child": "child:v1"}
    cached._active_available_sub_agent_ids = frozenset({"child"})
    live = _snapshot("root", "MainAgent")
    relationships = _relationships(root=("child",))["root"]

    with (
        patch("agentflow_core.bootstrap.database_registry.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True),
        patch("agentflow_core.agents.agent_factory.AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True),
        patch(
            "agentflow_core.integrations.availability.agent_available_for_integrations",
            AsyncMock(return_value=False),
        ) as child_availability,
    ):
        assert not await _cached_agent_integration_availability_is_current(cached, live, relationships)
    child_availability.assert_awaited_once()

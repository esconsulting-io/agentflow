"""Tests for sub-agent relationship validation helpers."""

from __future__ import annotations

from collections import namedtuple
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock
import uuid

import pytest

from config.settings import DEFAULT_AGENT_LLM_CONFIG, DEFAULT_REFLECTION_LLM_MODEL
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.llm.response_formats import strict_json_schema
from framework.models.agent_models import AgentConfig
import framework.services.subagent_service as subagent_service
from framework.services.subagent_service import InvalidToolAssignmentsError, SubAgentService

pytestmark = pytest.mark.unit

_EMPTY_CREATE_RESOURCES = {
    "tool_ids": [],
    "kb_ids": [],
    "skill_ids": [],
    "artifact_ids": [],
    "guardrail_ids": [],
}

_ToolRow = namedtuple("_ToolRow", ["id", "name"])
_ArtifactRow = namedtuple("_ArtifactRow", ["id", "name", "available", "actively_assigned"])


class _Result:
    def __init__(
        self,
        rows: list[tuple[Any, ...]] | None = None,
        exists: bool = False,
        rowcount: int = 0,
    ):
        self._rows = rows or []
        self._exists = exists
        self.rowcount = rowcount

    def first(self):
        if self._rows:
            return self._rows[0]
        return (1,) if self._exists else None

    def fetchall(self):
        return self._rows

    def scalars(self):
        return _ScalarResult(self._rows)


class _ScalarResult:
    def __init__(self, rows: list[tuple[Any, ...]]):
        self._rows = rows

    def all(self):
        return [row[0] if isinstance(row, tuple) else row for row in self._rows]


@dataclass
class _DbAgent:
    id: str
    name: str
    label: str | None = None
    description: str | None = None
    icon: str | None = None
    icon_type: str = "heroicon"
    created_by_user_id: str | None = None
    is_system_agent: bool = True
    sub_agent_count: int = 0
    llm_config: dict[str, Any] | None = None
    memory_policy: dict[str, Any] = field(default_factory=dict)
    system_prompt: str | None = None
    custom_instructions: str | None = None
    prompt_chips: list[dict[str, str]] | None = None
    additional_context: dict[str, Any] | None = None
    max_turns: int = 10
    voice: str = "default"
    style: str = "default"
    verbosity: str = "medium"
    kb_retrieval_options: dict[str, Any] = field(default_factory=dict)
    automatic: bool = False
    enable_reflection: bool = False
    retrieval_mode: str = "both"
    max_reflection_attempts: int = 3
    reflection_model: str = DEFAULT_REFLECTION_LLM_MODEL
    reflection_criteria: str | None = None
    keep_messages: int = 5
    extra_metadata: dict[str, Any] | None = None
    created_at: Any = None
    updated_at: Any = None
    is_active: bool = True

    @classmethod
    def from_config(cls, agent: AgentConfig) -> _DbAgent:
        return cls(
            id=agent.id,
            name=agent.name,
            label=agent.label,
            description=agent.description,
            icon=agent.icon,
            icon_type=agent.icon_type,
            created_by_user_id=agent.created_by_user_id,
            is_system_agent=agent.is_system_agent,
            sub_agent_count=agent.sub_agent_count,
            llm_config=agent.llm_config,
            memory_policy=agent.memory_policy.model_dump(),
            prompt_chips=(
                [prompt_chip.model_dump() for prompt_chip in agent.prompt_chips]
                if agent.prompt_chips is not None
                else None
            ),
            additional_context=agent.additional_context,
            max_turns=agent.max_turns,
            voice=agent.voice,
            style=agent.style,
            verbosity=agent.verbosity,
            enable_reflection=agent.enable_reflection,
            max_reflection_attempts=agent.max_reflection_attempts,
            reflection_model=agent.reflection_model,
            reflection_criteria=agent.reflection_criteria,
            keep_messages=agent.keep_messages,
            extra_metadata=agent.metadata,
            created_at=agent.created_at,
            updated_at=agent.updated_at,
            is_active=agent.is_active,
        )


@dataclass
class _FakeSession:
    edges: dict[tuple[str, str], bool]
    agents: dict[str, AgentConfig]
    inserted_edges: list[tuple[str, str]]
    count_refreshes: list[str]
    executed_sql: list[str]
    agents_db: Any = None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None):
        sql = str(statement)
        bound_params = params or getattr(statement.compile(), "params", {})
        self.executed_sql.append(sql)
        if "FROM skills" in sql:
            return _Result(rows=[(skill_id,) for skill_id in self._requested_active_catalog_ids(bound_params, "skill")])
        if "FROM artifacts" in sql:
            return _Result(
                rows=[
                    _ArtifactRow(
                        id=artifact_id,
                        name=artifact_id,
                        available=True,
                        actively_assigned=False,
                    )
                    for artifact_id in self._requested_active_catalog_ids(bound_params, "artifact")
                ]
            )
        if "FROM tools" in sql:
            requested = self._requested_values(bound_params)
            id_to_name = {tool_id: name for name, tool_id in self.agents_db.tool_ids.items()}
            # ``_ToolRow`` is a namedtuple: ``scalars()`` reads ``row[0]`` (the id)
            # while the requirements expander reads ``row.id`` / ``row.name``.
            return _Result(
                rows=[
                    _ToolRow(id=tool_id, name=id_to_name.get(tool_id, tool_id))
                    for tool_id in sorted(requested & self.agents_db.active_tool_ids)
                ]
            )
        if "FROM agents" in sql and "agents.id IN" in sql:
            requested_ids = {
                str(agent_id)
                for value in bound_params.values()
                for agent_id in (value if isinstance(value, list | tuple) else [value])
            }
            active_only = "agents.is_active IS true" in sql or "agents.is_active = true" in sql
            return _Result(
                rows=[
                    (agent_id,)
                    for agent_id in requested_ids
                    if agent_id in self.agents and (not active_only or self.agents[agent_id].is_active)
                ]
            )
        if sql.lstrip().startswith("SELECT agent_subagents.parent_id"):
            child_id = next(
                (str(value) for key, value in bound_params.items() if "child_id" in key),
                None,
            )
            return _Result(
                rows=[
                    (parent_id,)
                    for (parent_id, edge_child_id), enabled in self.edges.items()
                    if edge_child_id == child_id and enabled
                ]
            )
        if "JOIN agents" in sql and "agent_subagents" in sql:
            parent_id = bound_params.get("parent_id") or bound_params.get("parent_id_1")
            active_only = "agent_subagents.is_active IS true" in sql or "agent_subagents.is_active = true" in sql
            active_agents_only = "agents.is_active IS true" in sql or "agents.is_active = true" in sql
            exclude_system = "agents.is_system_agent IS false" in sql or "agents.is_system_agent = false" in sql
            rows = []
            for (parent, child_id), enabled in self.edges.items():
                if parent != parent_id or (active_only and not enabled):
                    continue
                child = self.agents.get(child_id)
                if (
                    child is None
                    or (active_agents_only and not child.is_active)
                    or (exclude_system and child.is_system_agent)
                ):
                    continue
                rows.append((_DbAgent.from_config(child), enabled))
            return _Result(rows=rows)
        if "SELECT parent_id, child_id FROM agent_subagents" in sql:
            return _Result(rows=[edge for edge, enabled in self.edges.items() if enabled])
        if "agent_subagents.child_id, agent_subagents.parent_id" in sql:
            requested_child_ids = {
                str(child_id)
                for value in bound_params.values()
                if isinstance(value, list | tuple)
                for child_id in value
            }
            return _Result(
                rows=sorted(
                    (child_id, parent_id)
                    for (parent_id, child_id), enabled in self.edges.items()
                    if enabled and (not requested_child_ids or child_id in requested_child_ids)
                )
            )
        if "SELECT child_id, is_active FROM agent_subagents" in sql:
            parent_id = params["parent_id"]
            active_only = "is_active = true" in sql
            rows = [
                (child_id, enabled)
                for (parent, child_id), enabled in self.edges.items()
                if parent == parent_id and (enabled or not active_only)
            ]
            return _Result(rows=rows)
        if "SELECT 1 FROM agent_subagents" in sql:
            edge = (params["parent_id"], params["child_id"])
            exists = edge in self.edges
            if "is_active = true" in sql:
                exists = exists and self.edges[edge]
            return _Result(exists=exists)
        if "SELECT is_active FROM agent_subagents" in sql:
            edge = (params["parent_id"], params["child_id"])
            if edge not in self.edges:
                return _Result()
            return _Result(rows=[(self.edges[edge],)])
        if "SELECT parent_id FROM agent_subagents" in sql:
            child_id = params["child_id"]
            rows = [(parent_id,) for (parent_id, child), enabled in self.edges.items() if child == child_id and enabled]
            return _Result(rows=rows)
        if "INSERT INTO agent_subagents" in sql:
            edge = (params["parent_id"], params["child_id"])
            self.inserted_edges.append(edge)
            self.edges[edge] = True
            return _Result(rowcount=1)
        if "UPDATE agent_subagents" in sql:
            edge = (params["parent_id"], params["child_id"])
            if edge not in self.edges:
                return _Result(rowcount=0)
            self.edges[edge] = bool(params.get("is_active", False))
            return _Result(rowcount=1)
        if "UPDATE agents SET sub_agent_count" in sql:
            self.count_refreshes.append(params["parent_id"])
            return _Result(rowcount=1)
        if "DELETE FROM agents" in sql:
            agent_id = next((str(value) for key, value in bound_params.items() if "id" in key), None)
            if agent_id is None or agent_id not in self.agents:
                return _Result(rowcount=0)
            self.agents.pop(agent_id)
            self.edges = {edge: enabled for edge, enabled in self.edges.items() if agent_id not in edge}
            self.agents_db.deleted_agents.append(agent_id)
            return _Result(rowcount=1)
        return _Result()

    async def commit(self):
        self._committed = True

    async def flush(self):
        return None

    def _requested_active_catalog_ids(self, params: dict[str, Any], resource: str) -> list[str]:
        requested = self._requested_values(params)
        active_ids = self.agents_db.active_skill_ids if resource == "skill" else self.agents_db.active_artifact_ids
        return sorted(requested & active_ids)

    @staticmethod
    def _requested_values(params: dict[str, Any]) -> set[str]:
        requested: set[str] = set()
        for value in params.values():
            if isinstance(value, list | tuple):
                requested.update(str(item) for item in value)
        return requested


class _SessionContext:
    def __init__(self, session: _FakeSession):
        self._session = session

    async def __aenter__(self):
        # Model a fresh transaction: rows staged this transaction are rolled back
        # unless commit() runs, so a failure mid-transaction leaves nothing behind.
        self._session._committed = False
        self._session._staged_agent_ids = []
        self._session._staged_prompt_snapshots = []
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        if not self._session._committed:
            for staged_id in self._session._staged_agent_ids:
                self._session.agents.pop(staged_id, None)
            for snapshot in self._session._staged_prompt_snapshots:
                self._session.agents_db.prompt_snapshots.remove(snapshot)
        return False


class _FakeDB:
    def __init__(self, agents: dict[str, AgentConfig], edges: list[tuple[str, str]]):
        self.agents = agents
        self.session = _FakeSession(
            edges=dict.fromkeys(edges, True),
            agents=agents,
            inserted_edges=[],
            count_refreshes=[],
            executed_sql=[],
        )
        self.session.agents_db = self
        self.updates: list[tuple[str, dict[str, Any]]] = []
        self.deleted_agents: list[str] = []
        self.tool_ids = {
            name: str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://agentflow.test/tools/{name}"))
            for name in ("kept_tool", "new_tool", "old_tool", "stale_db_tool")
        }
        self.active_tool_ids: set[str] = set(self.tool_ids.values())
        self.tool_assignments: dict[str, set[str]] = {}
        self.replaced_tool_assignments: list[tuple[str, list[str]]] = []
        self.active_knowledge_bases: dict[str, set[str]] = {}
        self.active_skill_ids: set[str] = set()
        self.active_artifact_ids: set[str] = set()
        self.active_skills: dict[str, set[str]] = {}
        self.active_artifacts: dict[str, set[str]] = {}
        self.artifact_assignment_sources: dict[str, str] = {}
        self.assigned_knowledge_bases: list[tuple[str, str]] = []
        self.unassigned_knowledge_bases: list[tuple[str, str]] = []
        self.assigned_skills: list[tuple[str, str]] = []
        self.unassigned_skills: list[tuple[str, str]] = []
        self.assigned_artifacts: list[tuple[str, str]] = []
        self.unassigned_artifacts: list[tuple[str, str]] = []
        self.seeded_guardrails: list[tuple[str, str]] = []
        self.guardrail_assignment_selections: list[tuple[str, list[str]]] = []
        self.prompt_snapshots: list[dict[str, Any]] = []
        self.fail_assign_tool_id: str | None = None
        self.tool_approval_overrides: dict[str, bool] = {}
        self.get_agent_calls: list[str] = []
        self.fail_guardrail_seed = False

    def async_session_factory(self):
        return _SessionContext(self.session)

    async def lock_agent_model_policy_in_session(self, _session):
        pass  # Policy serialization is covered against real PostgreSQL.

    async def get_agent(self, agent_id: str):
        self.get_agent_calls.append(agent_id)
        return self.agents.get(agent_id)

    async def list_prompt_blocks(self, **_kwargs):
        return []

    async def seed_agent_prompt_snapshot_in_session(
        self,
        session: _FakeSession,
        *,
        agent_id: str,
        block_ids: list[str],
        snapshot_blocks: list[dict[str, Any]],
        actor_user_id: str | None,
    ) -> int:
        if getattr(self, "fail_prompt_snapshot", False):
            raise RuntimeError("simulated prompt snapshot failure")
        snapshot = {
            "agent_id": agent_id,
            "block_ids": list(block_ids),
            "snapshot_blocks": list(snapshot_blocks),
            "actor_user_id": actor_user_id,
        }
        self.prompt_snapshots.append(snapshot)
        session._staged_prompt_snapshots.append(snapshot)
        return 1

    async def update_agent(self, agent_id: str, updates: dict[str, Any]):
        self.updates.append((agent_id, updates))
        agent = self.agents.get(agent_id)
        if agent is None:
            return None
        return agent.model_copy(update=updates)

    async def update_agent_configuration_in_session(
        self,
        _session: _FakeSession,
        agent_id: str,
        updates: dict[str, Any],
        *,
        tool_ids: list[str] | None = None,
        kb_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        artifact_ids: list[str] | None = None,
        guardrail_ids: list[str] | None = None,
        tool_approval_overrides: dict[str, bool] | None = None,
        preserve_existing_tool_sources: bool = False,
    ):
        if tool_ids is not None and self.fail_assign_tool_id in tool_ids:
            raise RuntimeError(f"failed to assign {self.fail_assign_tool_id}")
        agent = self.agents.get(agent_id)
        if agent is None:
            return None
        updated = await self.update_agent(agent_id, updates) if updates else agent
        await self.replace_agent_assignments_in_session(
            _session,
            agent_id,
            tool_ids=tool_ids,
            kb_ids=kb_ids,
            skill_ids=skill_ids,
            artifact_ids=artifact_ids,
            guardrail_ids=guardrail_ids,
            tool_approval_overrides=tool_approval_overrides,
            preserve_existing_tool_sources=preserve_existing_tool_sources,
        )
        return updated

    async def create_agent(self, agent_config: AgentConfig):
        self.agents[agent_config.id] = agent_config
        return agent_config

    async def create_agent_in_session(self, _session: _FakeSession, agent_config: AgentConfig):
        self.agents[agent_config.id] = agent_config
        # Stage for rollback: removed on transaction exit unless commit() ran.
        _session._staged_agent_ids.append(agent_config.id)
        return agent_config

    async def replace_agent_assignments_in_session(
        self,
        _session: _FakeSession,
        agent_id: str,
        *,
        tool_ids: list[str] | None = None,
        kb_ids: list[str] | None = None,
        skill_ids: list[str] | None = None,
        artifact_ids: list[str] | None = None,
        guardrail_ids: list[str] | None = None,
        artifact_assignment_source: str = "user",
        tool_approval_overrides: dict[str, bool] | None = None,
        preserve_existing_tool_sources: bool = False,
    ):
        if guardrail_ids is not None:
            self.guardrail_assignment_selections.append((agent_id, list(guardrail_ids)))
        if tool_ids is not None:
            await self.replace_agent_tool_assignments(agent_id, tool_ids)
        resources = (
            (kb_ids, self.active_knowledge_bases, self.assigned_knowledge_bases, self.unassigned_knowledge_bases),
            (skill_ids, self.active_skills, self.assigned_skills, self.unassigned_skills),
            (artifact_ids, self.active_artifacts, self.assigned_artifacts, self.unassigned_artifacts),
        )
        for resource_ids, active_by_agent, assigned, unassigned in resources:
            if resource_ids is None:
                continue
            current_ids = active_by_agent.setdefault(agent_id, set())
            desired_ids = set(resource_ids)
            assigned.extend((agent_id, resource_id) for resource_id in desired_ids - current_ids)
            unassigned.extend((agent_id, resource_id) for resource_id in current_ids - desired_ids)
            active_by_agent[agent_id] = desired_ids
        if artifact_ids is not None:
            self.artifact_assignment_sources.update(dict.fromkeys(artifact_ids, artifact_assignment_source))
        if tool_approval_overrides is not None:
            missing_tool_id = next(
                (
                    tool_id
                    for tool_id in tool_approval_overrides
                    if tool_id not in self.tool_assignments.get(agent_id, set())
                ),
                None,
            )
            if missing_tool_id is not None:
                raise InvalidToolAssignmentsError(
                    f"Active tool assignment '{missing_tool_id}' not found for agent '{agent_id}'"
                )
            self.tool_approval_overrides = dict(tool_approval_overrides)

    async def delete_agent(self, agent_id: str):
        self.deleted_agents.append(agent_id)
        existed = self.agents.pop(agent_id, None) is not None
        self.session.edges = {edge: enabled for edge, enabled in self.session.edges.items() if agent_id not in edge}
        return existed

    async def replace_agent_tool_assignments(self, agent_id: str, tool_ids: list[str]):
        if self.fail_assign_tool_id in tool_ids:
            raise RuntimeError(f"failed to assign {self.fail_assign_tool_id}")
        desired_ids = list(tool_ids)
        self.replaced_tool_assignments.append((agent_id, desired_ids))
        self.tool_assignments[agent_id] = set(desired_ids)

    async def assign_knowledge_base(self, agent_id: str, knowledge_base_id: str):
        self.assigned_knowledge_bases.append((agent_id, knowledge_base_id))
        self.active_knowledge_bases.setdefault(agent_id, set()).add(knowledge_base_id)
        return True

    async def unassign_knowledge_base(self, agent_id: str, knowledge_base_id: str):
        self.unassigned_knowledge_bases.append((agent_id, knowledge_base_id))
        self.active_knowledge_bases.setdefault(agent_id, set()).discard(knowledge_base_id)
        return True

    async def get_knowledge_bases(self, agent_id: str):
        return sorted(self.active_knowledge_bases.get(agent_id, set()))

    async def assign_skill(self, agent_id: str, skill_id: str):
        self.assigned_skills.append((agent_id, skill_id))
        self.active_skills.setdefault(agent_id, set()).add(skill_id)
        return True

    async def unassign_skill(self, agent_id: str, skill_id: str):
        self.unassigned_skills.append((agent_id, skill_id))
        self.active_skills.setdefault(agent_id, set()).discard(skill_id)
        return True

    async def get_skills(self, agent_id: str):
        return sorted(self.active_skills.get(agent_id, set()))

    async def assign_artifact(self, agent_id: str, artifact_id: str):
        self.assigned_artifacts.append((agent_id, artifact_id))
        self.active_artifacts.setdefault(agent_id, set()).add(artifact_id)
        return True

    async def unassign_artifact(self, agent_id: str, artifact_id: str):
        self.unassigned_artifacts.append((agent_id, artifact_id))
        self.active_artifacts.setdefault(agent_id, set()).discard(artifact_id)
        return True

    async def get_artifacts(self, agent_id: str):
        return sorted(self.active_artifacts.get(agent_id, set()))

    async def assign_guardrail_if_absent_in_session(
        self,
        session,
        agent_id: str,
        guardrail_id: str,
        *,
        is_active: bool = True,
        assignment_source: str | None = None,
    ):
        if getattr(self, "fail_guardrail_seed", False):
            raise RuntimeError("simulated guardrail seeding failure")
        if is_active:
            self.seeded_guardrails.append((agent_id, guardrail_id))

    async def validate_guardrail_assignments_in_session(
        self,
        _session,
        _agent_id: str,
        _guardrail_ids: list[str],
    ) -> None:
        return None


def _agent(agent_id: str, name: str) -> AgentConfig:
    return AgentConfig(id=agent_id, name=name)


@pytest.fixture
def fake_database(monkeypatch):
    previous_tenant = get_current_tenant()
    db = _FakeDB(
        agents={
            "parent": _agent("parent", "Parent"),
            "child": _agent("child", "Child"),
            "user_child": AgentConfig(id="user_child", name="UserChild", is_system_agent=False),
            "a": _agent("a", "A"),
            "b": _agent("b", "B"),
            "c": _agent("c", "C"),
        },
        edges=[("parent", "child"), ("parent", "user_child"), ("b", "c"), ("c", "a")],
    )

    async def _get_database():
        return db

    monkeypatch.setattr("framework.services.subagent_service.get_database", _get_database)
    set_current_tenant("tenant-a")
    try:
        yield db
    finally:
        set_current_tenant(previous_tenant)


async def test_require_sub_agent_enforces_parent_child_relationship(fake_database):
    child = await SubAgentService.require_sub_agent("parent", "child")

    assert child.id == "child"


async def test_require_sub_agent_rejects_unrelated_child(fake_database):
    with pytest.raises(LookupError):
        await SubAgentService.require_sub_agent("parent", "a")


async def test_require_sub_agent_excludes_disabled_relationship_by_default(fake_database):
    fake_database.session.edges[("parent", "a")] = False

    with pytest.raises(LookupError):
        await SubAgentService.require_sub_agent("parent", "a")

    child = await SubAgentService.require_sub_agent("parent", "a", include_disabled=True)
    assert child.id == "a"


async def test_list_sub_agent_relationships_can_include_disabled(fake_database):
    fake_database.session.edges[("parent", "a")] = False

    active_relationships = await SubAgentService.list_sub_agent_relationships("parent")
    assert [(agent.id, enabled) for agent, enabled in active_relationships] == [("child", True), ("user_child", True)]

    all_relationships = await SubAgentService.list_sub_agent_relationships("parent", include_disabled=True)
    assert [(agent.id, enabled) for agent, enabled in all_relationships] == [
        ("child", True),
        ("user_child", True),
        ("a", False),
    ]
    assert fake_database.get_agent_calls == []
    assert len(fake_database.session.executed_sql) == 2
    assert all("JOIN agents" in sql for sql in fake_database.session.executed_sql)


async def test_list_sub_agent_relationships_always_excludes_inactive_agents(fake_database):
    fake_database.agents["child"].is_active = False

    relationships = await SubAgentService.list_sub_agent_relationships("parent", include_disabled=True)

    assert [(agent.id, enabled) for agent, enabled in relationships] == [("user_child", True)]
    assert "agents.is_active IS true" in fake_database.session.executed_sql[-1]


async def test_would_create_cycle_detects_descendant_path(fake_database):
    assert await SubAgentService.would_create_cycle("a", "b") is True
    assert await SubAgentService.would_create_cycle("parent", "parent") is True
    assert await SubAgentService.would_create_cycle("parent", "a") is False


async def test_enable_relationship_rejects_cycles(fake_database):
    fake_database.session.edges[("a", "b")] = False

    with pytest.raises(ValueError, match="cycle"):
        await SubAgentService.set_relationship_enabled("a", "b", True)

    assert ("a", "b") not in fake_database.session.inserted_edges


async def test_enable_relationship_locks_before_cycle_check(fake_database):
    """The advisory lock must be taken before the graph is read, so concurrent
    opposing inserts serialize and the second observes the first's edge."""
    fake_database.session.edges[("parent", "a")] = False
    await SubAgentService.set_relationship_enabled("parent", "a", True)

    executed = fake_database.session.executed_sql
    lock_index = next(i for i, sql in enumerate(executed) if "pg_advisory_xact_lock" in sql)
    read_index = next(i for i, sql in enumerate(executed) if "SELECT parent_id, child_id FROM agent_subagents" in sql)
    update_index = next(i for i, sql in enumerate(executed) if "UPDATE agent_subagents" in sql)
    assert lock_index < read_index < update_index


async def test_enable_relationship_uses_graph_wide_lock_key(fake_database):
    """Every graph mutation shares one lock so longer concurrent cycles serialize."""
    assert SubAgentService._cycle_lock_key() == "subagent-relationship-graph"


async def test_enable_relationship_rejects_cycle_from_concurrent_edge(fake_database):
    """Second inserter observing the first's edge (within the locked transaction)
    must reject the opposing edge as a cycle rather than persist it."""
    fake_database.session.edges[("parent", "a")] = False
    fake_database.session.edges[("a", "parent")] = False
    await SubAgentService.set_relationship_enabled("parent", "a", True)
    assert fake_database.session.edges[("parent", "a")] is True

    with pytest.raises(ValueError, match="cycle"):
        await SubAgentService.set_relationship_enabled("a", "parent", True)

    assert fake_database.session.edges[("a", "parent")] is False


async def test_set_relationship_enabled_filters_relationship_after_disable(fake_database):
    assert await SubAgentService.set_relationship_enabled("parent", "child", False) is True
    assert fake_database.session.edges[("parent", "child")] is False
    assert await SubAgentService.relationship_exists("parent", "child") is False
    assert await SubAgentService.relationship_exists("parent", "child", include_disabled=True) is True
    assert await SubAgentService.get_relationship_enabled("parent", "child") is False
    assert fake_database.session.count_refreshes == ["parent"]
    assert any("pg_advisory_xact_lock" in sql for sql in fake_database.session.executed_sql)


async def test_set_relationship_enabled_returns_false_for_missing_relationship(fake_database):
    assert ("parent", "a") not in fake_database.session.edges

    assert await SubAgentService.set_relationship_enabled("parent", "a", True) is False

    assert ("parent", "a") not in fake_database.session.edges
    assert fake_database.session.inserted_edges == []
    assert fake_database.session.count_refreshes == []


async def test_list_parent_agent_ids_returns_all_active_parents(fake_database):
    fake_database.session.edges[("a", "child")] = True
    fake_database.session.edges[("b", "child")] = False

    assert await SubAgentService.list_parent_agent_ids("child") == ["a", "parent"]


async def test_set_parent_agent_ids_replaces_the_active_parent_set(fake_database):
    assert await SubAgentService.set_parent_agent_ids("child", ["a", "b"]) == ["a", "b"]

    assert fake_database.session.edges[("parent", "child")] is False
    assert fake_database.session.edges[("a", "child")] is True
    assert fake_database.session.edges[("b", "child")] is True
    assert set(fake_database.session.count_refreshes) == {"parent", "a", "b"}


async def test_set_parent_agent_ids_rejects_a_cycle_without_changing_edges(fake_database):
    original_edges = dict(fake_database.session.edges)

    with pytest.raises(ValueError, match="cycle"):
        await SubAgentService.set_parent_agent_ids("b", ["a"])

    assert fake_database.session.edges == original_edges


async def test_set_parent_agent_ids_rejects_missing_parents(fake_database):
    with pytest.raises(LookupError, match="missing"):
        await SubAgentService.set_parent_agent_ids("child", ["missing"])


async def test_set_parent_agent_ids_rejects_inactive_parents(fake_database):
    fake_database.agents["b"] = fake_database.agents["b"].model_copy(update={"is_active": False})

    with pytest.raises(LookupError, match="b"):
        await SubAgentService.set_parent_agent_ids("child", ["b"])


async def test_update_sub_agent_can_attach_an_unrelated_route_parent(fake_database):
    await SubAgentService.update_sub_agent(
        "user_child",
        {"parent_ids": ["a"]},
        parent_agent_id="a",
    )

    assert fake_database.session.edges[("parent", "user_child")] is False
    assert fake_database.session.edges[("a", "user_child")] is True


async def test_update_user_sub_agent_preserves_empty_and_null_prompt_chip_overrides(fake_database):
    disabled = await SubAgentService.update_sub_agent("user_child", {"prompt_chips": []})
    inherited = await SubAgentService.update_sub_agent("user_child", {"prompt_chips": None})

    assert disabled.prompt_chips == []
    assert inherited.prompt_chips is None
    assert fake_database.updates[-2:] == [
        ("user_child", {"prompt_chips": []}),
        ("user_child", {"prompt_chips": None}),
    ]


async def test_update_sub_agent_rejects_an_unrelated_route_without_attachment(fake_database):
    with pytest.raises(LookupError, match="not assigned"):
        await SubAgentService.update_sub_agent(
            "user_child",
            {"description": "Unscoped update"},
            parent_agent_id="a",
        )


async def test_update_system_sub_agent_allows_parent_assignments(fake_database):
    updated = await SubAgentService.update_sub_agent(
        "child",
        {"parent_ids": ["a"]},
        parent_agent_id="parent",
    )

    assert updated is fake_database.agents["child"]
    assert fake_database.updates == []
    assert fake_database.session.edges[("parent", "child")] is False
    assert fake_database.session.edges[("a", "child")] is True


async def test_update_system_sub_agent_accepts_exact_resource_snapshot(fake_database, monkeypatch):
    tool_id = fake_database.tool_ids["new_tool"]
    old_kb_id, new_kb_id = (str(uuid.uuid4()) for _ in range(2))
    old_skill_id, new_skill_id = (str(uuid.uuid4()) for _ in range(2))
    old_artifact_id, new_artifact_id = (str(uuid.uuid4()) for _ in range(2))
    fake_database.active_knowledge_bases["child"] = {old_kb_id}
    fake_database.active_skills["child"] = {old_skill_id}
    fake_database.active_artifacts["child"] = {old_artifact_id}
    fake_database.active_skill_ids.add(new_skill_id)
    fake_database.active_artifact_ids.add(new_artifact_id)
    validate_kbs = AsyncMock(return_value=[new_kb_id])
    monkeypatch.setattr(
        "framework.services.subagent_service.validate_knowledge_base_ids",
        validate_kbs,
    )
    resolve_snapshot = AsyncMock(return_value=([tool_id], False))
    monkeypatch.setattr(
        "framework.services.subagent_service.resolve_agent_tool_snapshot",
        resolve_snapshot,
    )

    updated = await SubAgentService.update_sub_agent(
        "child",
        {
            "tool_ids": [tool_id],
            "kb_ids": [new_kb_id],
            "skill_ids": [new_skill_id],
            "artifact_ids": [new_artifact_id],
            "tool_approval_overrides": {tool_id: True},
        },
    )

    assert updated is fake_database.agents["child"]
    assert validate_kbs.await_count == 2
    assert validate_kbs.await_args_list[1].args[1] == [new_kb_id]
    resolve_snapshot.assert_awaited_once_with(
        fake_database.session,
        "child",
        requested_tool_ids=[tool_id],
        requested_kb_ids=[new_kb_id],
        requested_skill_ids=[new_skill_id],
        requested_artifact_ids=[new_artifact_id],
    )
    assert fake_database.replaced_tool_assignments == [("child", [tool_id])]
    assert fake_database.active_knowledge_bases["child"] == {new_kb_id}
    assert fake_database.active_skills["child"] == {new_skill_id}
    assert fake_database.active_artifacts["child"] == {new_artifact_id}
    assert fake_database.unassigned_knowledge_bases == [("child", old_kb_id)]
    assert fake_database.unassigned_skills == [("child", old_skill_id)]
    assert fake_database.unassigned_artifacts == [("child", old_artifact_id)]
    assert fake_database.tool_approval_overrides == {tool_id: True}
    assert fake_database.updates == []


@pytest.mark.parametrize(
    ("updates", "message"),
    [
        ({"description": "Tenant override"}, "Cannot edit system agent configuration"),
        ({"llm_config": {"model": "openai/gpt-5.4-mini"}}, "code-owned keys cannot be edited: model"),
    ],
)
async def test_update_system_sub_agent_rejects_configuration_updates(fake_database, updates, message):
    with pytest.raises(PermissionError, match=message):
        await SubAgentService.update_sub_agent("child", updates)

    assert fake_database.updates == []


async def test_update_system_sub_agent_allows_tenant_owned_reflection_configuration(fake_database):
    updated = await SubAgentService.update_sub_agent(
        "child",
        {
            "enable_reflection": True,
            "max_reflection_attempts": 2,
            "reflection_model": "openai/gpt-5.4-mini",
        },
    )

    assert updated is not None
    assert updated.enable_reflection is True
    assert updated.max_reflection_attempts == 2
    assert updated.reflection_model == "openai/gpt-5.4-mini"
    assert fake_database.updates == [
        (
            "child",
            {
                "enable_reflection": True,
                "max_reflection_attempts": 2,
                "reflection_model": "openai/gpt-5.4-mini",
            },
        )
    ]


async def test_update_system_sub_agent_stores_tenant_require_approval_override(fake_database):
    """Requires approval is a tenant setting for code-defined sub-agents too.

    The decorator only supplies the default, so the PATCH must be accepted and
    persisted as ``extra_metadata.require_approval`` — the value
    ``AgentFactory.sub_agent_approval_config`` reads back for dispatch.
    """
    updated = await SubAgentService.update_sub_agent("child", {"require_approval": True})

    assert updated is not None
    assert updated.metadata["require_approval"] is True
    assert fake_database.updates == [("child", {"metadata": {"require_approval": True}})]


async def test_update_sub_agent_clears_reflection_model_to_inherit(fake_database):
    # An explicit null in the updates dict must reach the write path so the
    # column is cleared (switch to inherit), not silently dropped.
    updated = await SubAgentService.update_sub_agent("child", {"reflection_model": None})

    assert updated is not None
    assert updated.reflection_model is None
    assert fake_database.updates == [("child", {"reflection_model": None})]


@pytest.mark.parametrize(
    "invalid_model",
    ["", "openai/not-in-the-catalog", "openrouter/poolside/laguna-s-2.1"],
)
async def test_update_sub_agent_rejects_invalid_reflection_model_before_write(fake_database, invalid_model):
    with pytest.raises(ValueError):
        await SubAgentService.update_sub_agent("child", {"reflection_model": invalid_model})

    assert fake_database.updates == []


async def test_update_sub_agent_clears_reflection_criteria(fake_database):
    # An explicit null in the updates dict must reach the write path so the
    # rubric addendum is cleared, not silently dropped.
    updated = await SubAgentService.update_sub_agent("child", {"reflection_criteria": None})

    assert updated is not None
    assert updated.reflection_criteria is None
    assert fake_database.updates == [("child", {"reflection_criteria": None})]


async def test_delete_sub_agent_refreshes_parent_count(fake_database):
    fake_database.session.edges[("a", "user_child")] = True

    assert await SubAgentService.delete_sub_agent("user_child", parent_agent_id="parent") is True

    assert fake_database.deleted_agents == ["user_child"]
    assert set(fake_database.session.count_refreshes) == {"a", "parent"}


async def test_delete_sub_agent_rejects_main_agent_even_when_not_marked_system(fake_database):
    fake_database.agents["child"] = fake_database.agents["child"].model_copy(
        update={"name": "MainAgent", "is_system_agent": False}
    )

    with pytest.raises(PermissionError, match="Cannot delete system agents"):
        await SubAgentService.delete_sub_agent("child", parent_agent_id="parent")


async def test_update_sub_agent_rejects_invalid_llm_config(fake_database):
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
    )

    with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
        await SubAgentService.update_sub_agent("user_child", {"llm_config": {"model": "null"}})

    assert fake_database.updates == []


async def test_update_sub_agent_preserves_existing_model_for_partial_llm_config(fake_database):
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        llm_config={**DEFAULT_AGENT_LLM_CONFIG, "model": "xai/grok-4", "temperature": 0.2, "max_tokens": 8000},
    )

    await SubAgentService.update_sub_agent("user_child", {"llm_config": {"temperature": 0.8}})

    _, updates = fake_database.updates[0]
    assert updates["llm_config"]["model"] == "xai/grok-4"
    assert updates["llm_config"]["temperature"] == 0.8
    assert updates["llm_config"]["max_tokens"] == 8000


async def test_update_sub_agent_can_remove_only_response_format(fake_database):
    response_format = strict_json_schema(
        "agent_response",
        properties={"answer": {"type": "string"}},
    )
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        llm_config={
            **DEFAULT_AGENT_LLM_CONFIG,
            "max_tokens": 9000,
            "response_format": response_format,
        },
    )

    await SubAgentService.update_sub_agent(
        "user_child",
        {"llm_config": {"response_format": None}},
    )

    _, updates = fake_database.updates[0]
    assert "response_format" not in updates["llm_config"]
    assert updates["llm_config"]["max_tokens"] == 9000


async def test_update_sub_agent_persists_llm_config_max_tokens(fake_database):
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
    )

    await SubAgentService.update_sub_agent("user_child", {"llm_config": {"max_tokens": 4096}})

    _, updates = fake_database.updates[0]
    assert updates["llm_config"]["max_tokens"] == 4096


async def test_update_sub_agent_rejects_invalid_llm_config_max_tokens(fake_database):
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
    )

    for invalid in (0, -5, True, "lots"):
        with pytest.raises(ValueError, match="llm_config.max_tokens must be"):
            await SubAgentService.update_sub_agent("user_child", {"llm_config": {"max_tokens": invalid}})

    assert fake_database.updates == []


async def test_update_sub_agent_syncs_tool_assignment_rows(fake_database, monkeypatch):
    kept_tool_id = fake_database.tool_ids["kept_tool"]
    new_tool_id = fake_database.tool_ids["new_tool"]
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        metadata={"label": "Old Label"},
    )
    monkeypatch.setattr(
        "framework.services.subagent_service.resolve_agent_tool_snapshot",
        AsyncMock(
            side_effect=lambda _session, _agent_id, *, requested_tool_ids, **_kwargs: (
                list(requested_tool_ids) if requested_tool_ids is not None else [],
                requested_tool_ids is None,
            )
        ),
    )

    await SubAgentService.update_sub_agent(
        "user_child",
        {"label": "New Label", "tool_ids": [kept_tool_id, new_tool_id]},
    )

    _, updates = fake_database.updates[0]
    assert updates["metadata"]["label"] == "New Label"
    assert "tool_assignments" not in updates["metadata"]
    assert "tool_count" not in updates
    assert fake_database.replaced_tool_assignments == [("user_child", [kept_tool_id, new_tool_id])]


async def test_update_sub_agent_syncs_skill_and_artifact_assignment_rows(fake_database, monkeypatch):
    old_skill_id = str(uuid.uuid4())
    new_skill_id = str(uuid.uuid4())
    old_artifact_id = str(uuid.uuid4())
    new_artifact_id = str(uuid.uuid4())
    fake_database.active_skill_ids.add(new_skill_id)
    fake_database.active_artifact_ids.add(new_artifact_id)
    fake_database.active_skills["user_child"] = {old_skill_id}
    fake_database.active_artifacts["user_child"] = {old_artifact_id}
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        metadata={
            "skill_ids": [old_skill_id],
            "artifact_ids": [old_artifact_id],
        },
    )
    monkeypatch.setattr(
        "framework.services.subagent_service.resolve_agent_tool_snapshot",
        AsyncMock(
            side_effect=lambda _session, _agent_id, *, requested_tool_ids, **_kwargs: (
                list(requested_tool_ids) if requested_tool_ids is not None else [],
                requested_tool_ids is None,
            )
        ),
    )

    await SubAgentService.update_sub_agent(
        "user_child",
        {
            "tool_ids": [],
            "skill_ids": [new_skill_id],
            "artifact_ids": [new_artifact_id],
        },
    )

    assert fake_database.updates == []
    assert fake_database.replaced_tool_assignments == [("user_child", [])]
    assert fake_database.assigned_skills == [("user_child", new_skill_id)]
    assert fake_database.unassigned_skills == [("user_child", old_skill_id)]
    assert fake_database.assigned_artifacts == [("user_child", new_artifact_id)]
    assert fake_database.unassigned_artifacts == [("user_child", old_artifact_id)]


@pytest.mark.asyncio
async def test_validate_guardrail_ids_uses_one_catalog_read_and_retains_active_hidden_assignments() -> None:
    db = AsyncMock()
    db.list_active_db_guardrails.return_value = [
        {"slug": "pii_detection", "id": "uuid-pii", "enabled": True, "available_in_catalog": True},
        {"slug": "roost_open_safety", "id": "uuid-roost", "enabled": True, "available_in_catalog": False},
    ]
    db.get_guardrails.return_value = ["roost_open_safety"]

    resolved = await subagent_service.validate_guardrail_ids(
        db,
        ["pii_detection", "roost_open_safety"],
        agent_id="agent-1",
    )

    assert resolved == ["uuid-pii", "uuid-roost"]
    db.list_active_db_guardrails.assert_awaited_once()
    db.get_guardrails.assert_awaited_once_with("agent-1")


@pytest.mark.asyncio
async def test_validate_guardrail_ids_rejects_new_hidden_assignments() -> None:
    db = AsyncMock()
    db.list_active_db_guardrails.return_value = [
        {"slug": "roost_open_safety", "id": "uuid-roost", "enabled": True, "available_in_catalog": False},
    ]
    db.get_guardrails.return_value = []

    with pytest.raises(ValueError, match="unavailable in the catalog"):
        await subagent_service.validate_guardrail_ids(
            db,
            ["roost_open_safety"],
            agent_id="agent-1",
        )


@pytest.mark.asyncio
async def test_update_sub_agent_persists_exact_guardrail_selection(fake_database, monkeypatch):
    monkeypatch.setattr(
        subagent_service,
        "validate_guardrail_ids",
        AsyncMock(return_value=["guardrail-uuid"]),
    )

    await SubAgentService.update_sub_agent(
        "user_child",
        {"guardrail_ids": ["pii_detection"]},
    )

    assert fake_database.guardrail_assignment_selections == [
        ("user_child", ["guardrail-uuid"]),
    ]


async def test_update_sub_agent_persists_dispatch_approval_in_metadata(fake_database):
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        metadata={"color": "blue", "label": "Old Label"},
    )

    await SubAgentService.update_sub_agent("user_child", {"label": "", "require_approval": True})

    _, updates = fake_database.updates[0]
    assert updates["metadata"] == {
        "color": "blue",
        "require_approval": True,
    }


async def test_update_sub_agent_does_not_write_duplicate_metadata_when_tool_row_sync_fails(fake_database, monkeypatch):
    kept_tool_id = fake_database.tool_ids["kept_tool"]
    new_tool_id = fake_database.tool_ids["new_tool"]
    fake_database.fail_assign_tool_id = new_tool_id
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        metadata={"color": "blue"},
    )
    monkeypatch.setattr(
        "framework.services.subagent_service.resolve_agent_tool_snapshot",
        AsyncMock(
            side_effect=lambda _session, _agent_id, *, requested_tool_ids, **_kwargs: (
                list(requested_tool_ids) if requested_tool_ids is not None else [],
                requested_tool_ids is None,
            )
        ),
    )

    with pytest.raises(RuntimeError, match=new_tool_id):
        await SubAgentService.update_sub_agent("user_child", {"tool_ids": [kept_tool_id, new_tool_id]})

    assert fake_database.updates == []


@pytest.mark.asyncio
async def test_create_sub_agent_activates_initial_tool_assignment_rows(fake_database, monkeypatch):
    kept_tool_id = fake_database.tool_ids["kept_tool"]
    new_tool_id = fake_database.tool_ids["new_tool"]
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )
    invalidate_prompt_block_caches = AsyncMock()
    monkeypatch.setattr(
        "framework.services.subagent_service.invalidate_prompt_block_caches",
        invalidate_prompt_block_caches,
    )
    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="New Child",
        description="Created by the UI",
        label="Research Helper",
        require_approval=True,
        tool_ids=[kept_tool_id, new_tool_id],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        tool_approval_overrides={kept_tool_id: True},
        parent_ids=["parent", "a"],
    )

    assert created.name == "New Child"
    assert created.label == "Research Helper"
    assert "tool_assignments" not in created.metadata
    assert created.metadata["label"] == "Research Helper"
    assert created.metadata["require_approval"] is True
    assert created.llm_config == DEFAULT_AGENT_LLM_CONFIG
    assert created.max_turns == 25
    assert fake_database.replaced_tool_assignments == [(created.id, [kept_tool_id, new_tool_id])]
    assert fake_database.tool_approval_overrides == {kept_tool_id: True}
    assert "parent_agent_id" not in created.metadata
    assert fake_database.session.edges[("parent", created.id)] is True
    assert fake_database.session.edges[("a", created.id)] is True
    assert len(fake_database.prompt_snapshots) == 1
    prompt_snapshot = fake_database.prompt_snapshots[0]
    assert prompt_snapshot["agent_id"] == created.id
    assert prompt_snapshot["actor_user_id"] == "user-1"
    assert prompt_snapshot["block_ids"]
    assert [block["block_id"] for block in prompt_snapshot["snapshot_blocks"]]
    invalidate_prompt_block_caches.assert_awaited_once_with(
        {block["block_id"] for block in prompt_snapshot["snapshot_blocks"]},
        tenant_name="tenant-a",
    )


async def test_create_sub_agent_rejects_approval_override_for_unselected_tool(fake_database, monkeypatch):
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )
    kept_tool_id = fake_database.tool_ids["kept_tool"]
    new_tool_id = fake_database.tool_ids["new_tool"]

    with pytest.raises(InvalidToolAssignmentsError, match="Active tool assignment"):
        await SubAgentService.create_sub_agent(
            parent_agent_id="parent",
            user_id="user-1",
            name="Invalid Approval Child",
            description="Must fail before persistence.",
            tool_ids=[kept_tool_id],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
            tool_approval_overrides={new_tool_id: True},
        )


@pytest.mark.parametrize("tool_ids", [["not-a-uuid"], ["123E4567-E89B-12D3-A456-426614174000"]])
async def test_create_sub_agent_rejects_noncanonical_tool_ids_without_writes(
    fake_database,
    tool_ids: list[str],
) -> None:
    original_agent_ids = set(fake_database.agents)

    with pytest.raises(InvalidToolAssignmentsError, match="canonical UUID"):
        await SubAgentService.create_sub_agent(
            parent_agent_id="parent",
            user_id="user-1",
            name="Invalid Tool Child",
            description="Must fail before persistence.",
            tool_ids=tool_ids,
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
        )

    assert set(fake_database.agents) == original_agent_ids
    assert fake_database.replaced_tool_assignments == []


@pytest.mark.asyncio
async def test_create_sub_agent_with_explicit_empty_resources_writes_exact_empty_snapshot(fake_database, monkeypatch):
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )
    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="Empty Child",
        description="Created by the UI with default settings",
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
    )

    assert "tool_assignments" not in created.metadata
    assert "skill_ids" not in created.metadata
    assert "artifact_ids" not in created.metadata
    assert fake_database.replaced_tool_assignments == [(created.id, [])]
    assert fake_database.assigned_knowledge_bases == []
    assert fake_database.assigned_skills == []
    assert fake_database.assigned_artifacts == []
    assert fake_database.active_artifacts.get(created.id, set()) == set()


@pytest.mark.asyncio
async def test_create_sub_agent_preserves_an_explicit_empty_prompt_chip_list(fake_database, monkeypatch):
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )
    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="No Suggestions Child",
        description="Created without welcome suggestions",
        prompt_chips=[],
        **_EMPTY_CREATE_RESOURCES,
    )

    assert created.prompt_chips == []
    assert fake_database.agents[created.id].prompt_chips == []


@pytest.mark.asyncio
async def test_create_sub_agent_defaults_reflection_model_to_inherit(fake_database, monkeypatch):
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )
    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="Inheriting Child",
        description="Created without a pinned judge",
        **_EMPTY_CREATE_RESOURCES,
    )

    # Omitted reflection_model stores null (inherit the tenant/global judge).
    assert created.reflection_model is None
    assert fake_database.agents[created.id].reflection_model is None


@pytest.mark.asyncio
async def test_create_sub_agent_pins_explicit_reflection_model(fake_database, monkeypatch):
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )
    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="Pinned Child",
        description="Created with a concrete judge",
        reflection_model="openai/gpt-5.4-mini",
        **_EMPTY_CREATE_RESOURCES,
    )

    assert created.reflection_model == "openai/gpt-5.4-mini"
    assert fake_database.agents[created.id].reflection_model == "openai/gpt-5.4-mini"


@pytest.mark.asyncio
async def test_create_sub_agent_assigns_selected_skills_and_artifacts(fake_database, monkeypatch):
    skill_id = str(uuid.uuid4())
    artifact_id = str(uuid.uuid4())
    fake_database.active_skill_ids.add(skill_id)
    fake_database.active_artifact_ids.add(artifact_id)
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )

    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="Resource Child",
        description="Created by the UI with selected resources",
        tool_ids=[],
        kb_ids=[],
        skill_ids=[skill_id],
        artifact_ids=[artifact_id],
        guardrail_ids=[],
    )

    assert "skill_ids" not in created.metadata
    assert "artifact_ids" not in created.metadata
    assert fake_database.assigned_skills == [(created.id, skill_id)]
    assert fake_database.active_artifacts.get(created.id, set()) == {artifact_id}
    assert fake_database.artifact_assignment_sources[artifact_id] == "user"
    assert fake_database.seeded_guardrails == []


@pytest.mark.asyncio
async def test_create_sub_agent_rolls_back_when_guardrail_seeding_fails(fake_database, monkeypatch):
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )
    # Seeding runs on the same transaction as the agent insert; a failure must
    # abort the whole transaction so no unguarded agent is left persisted.
    fake_database.fail_guardrail_seed = True

    with pytest.raises(RuntimeError, match="simulated guardrail seeding failure"):
        await SubAgentService.create_sub_agent(
            parent_agent_id="parent",
            user_id="user-1",
            name="Rollback Child",
            description="Seeding fails, so this agent must not persist",
            **_EMPTY_CREATE_RESOURCES,
        )

    # No agent named "Rollback Child" survived — the transaction rolled back, so
    # there is no persisted agent with zero guardrail bindings.
    assert all(agent.name != "Rollback Child" for agent in fake_database.agents.values())
    assert fake_database.seeded_guardrails == []


@pytest.mark.asyncio
async def test_create_sub_agent_rolls_back_when_prompt_snapshot_fails(fake_database, monkeypatch):
    monkeypatch.setattr(
        "framework.services.subagent_service.expand_required_tool_ids",
        AsyncMock(side_effect=lambda _database, *, tool_ids, **_kwargs: tool_ids),
    )
    fake_database.fail_prompt_snapshot = True

    with pytest.raises(RuntimeError, match="simulated prompt snapshot failure"):
        await SubAgentService.create_sub_agent(
            parent_agent_id="parent",
            user_id="user-1",
            name="Rollback Prompt Child",
            description="Prompt snapshot failure must roll back the agent",
            **_EMPTY_CREATE_RESOURCES,
        )

    assert all(agent.name != "Rollback Prompt Child" for agent in fake_database.agents.values())
    assert fake_database.prompt_snapshots == []


async def test_empty_parent_set_detaches_without_disabling_agent(fake_database):
    assert await SubAgentService.set_parent_agent_ids("child", []) == []
    assert fake_database.session.edges[("parent", "child")] is False
    assert fake_database.session.count_refreshes == ["parent"]
    assert await SubAgentService.list_parent_agent_ids("child") == []
    with pytest.raises(LookupError):
        await SubAgentService.require_sub_agent("a", "child")
    agent = await SubAgentService.require_sub_agent("a", "child", allow_unassigned=True)
    assert agent.id == "child"


async def test_create_parentless_agent_preserves_empty_set(fake_database, monkeypatch):
    monkeypatch.setattr("framework.guardrails.seeding.seed_default_guardrails_for_agent", AsyncMock(return_value=0))
    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="Standalone",
        description="No delegation parents",
        parent_ids=[],
        **_EMPTY_CREATE_RESOURCES,
    )
    assert not any(child == created.id and enabled for (_, child), enabled in fake_database.session.edges.items())
    assert await SubAgentService.list_parent_agent_ids(created.id) == []


async def test_unassigned_admin_catalog_excludes_main_agent(fake_database, monkeypatch):
    root = AgentConfig(id="main", name="MainAgent")
    standalone = AgentConfig(id="standalone", name="Standalone", is_system_agent=False)
    monkeypatch.setattr(subagent_service, "agent_model_to_config", lambda row: row)
    execute = AsyncMock(return_value=_Result(rows=[(root,), (standalone,)]))
    monkeypatch.setattr(fake_database.session, "execute", execute)
    assert [agent.id for agent in await SubAgentService.list_unassigned_agents()] == ["standalone"]
    query = str(execute.call_args.args[0])
    assert "NOT (EXISTS" in query
    assert "agent_subagents.is_active IS true" in query


async def test_unassigned_access_does_not_bypass_existing_parent_scope(fake_database):
    with pytest.raises(LookupError):
        await SubAgentService.require_sub_agent("a", "child", allow_unassigned=True)


@pytest.mark.parametrize("implementation_kind", ["dynamic", "main", "custom"])
def test_clone_implementation_guard_preserves_supported_behavior_and_rejects_custom_code(
    monkeypatch, implementation_kind
):
    from agents.main_agent import MainAgent
    from framework.agents.agent import Agent
    from framework.agents.agent_factory import AgentFactory

    class CustomAgent(Agent):
        async def custom_behavior(self):
            return "Cannot be copied as a configuration"

    monkeypatch.setattr(
        AgentFactory,
        "list_implementations",
        lambda: {"MainAgent": MainAgent if implementation_kind == "main" else CustomAgent},
    )
    source = AgentConfig(id="source", name="MainAgent", is_system_agent=implementation_kind != "dynamic")
    if implementation_kind == "custom":
        with pytest.raises(ValueError, match="custom code implementation"):
            subagent_service._require_supported_clone_implementation(source)
    else:
        subagent_service._require_supported_clone_implementation(source)

"""Tests for sub-agent relationship validation helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
import uuid

import pytest

from config.settings import DEFAULT_TOOL_LLM_CONFIG
from framework.models.agent_models import AgentConfig
from framework.services.subagent_service import InvalidToolAssignmentsError, SubAgentService

pytestmark = pytest.mark.unit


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
    tool_count: int = 0
    sub_agent_count: int = 0
    llm_config: dict[str, Any] | None = None
    system_prompt: str | None = None
    custom_instructions: str | None = None
    additional_context: dict[str, Any] | None = None
    max_turns: int = 10
    voice: str = "default"
    style: str = "default"
    verbosity: str = "medium"
    enable_reflection: bool = False
    max_reflection_attempts: int = 3
    max_conversation_messages: int = 50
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
            tool_count=agent.tool_count,
            sub_agent_count=agent.sub_agent_count,
            llm_config=agent.llm_config,
            system_prompt=agent.system_prompt,
            custom_instructions=agent.custom_instructions,
            additional_context=agent.additional_context,
            max_turns=agent.max_turns,
            voice=agent.voice,
            style=agent.style,
            verbosity=agent.verbosity,
            enable_reflection=agent.enable_reflection,
            max_reflection_attempts=agent.max_reflection_attempts,
            max_conversation_messages=agent.max_conversation_messages,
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
                rows=[(artifact_id,) for artifact_id in self._requested_active_catalog_ids(bound_params, "artifact")]
            )
        if "FROM tools" in sql:
            requested = self._requested_values(bound_params)
            return _Result(rows=[(name,) for name in sorted(requested & self.agents_db.active_tool_names)])
        if "JOIN agents" in sql and "agent_subagents" in sql:
            parent_id = bound_params.get("parent_id") or bound_params.get("parent_id_1")
            active_only = "agent_subagents.is_active IS true" in sql or "agent_subagents.is_active = true" in sql
            exclude_system = "agents.is_system_agent IS false" in sql or "agents.is_system_agent = false" in sql
            rows = []
            for (parent, child_id), enabled in self.edges.items():
                if parent != parent_id or (active_only and not enabled):
                    continue
                child = self.agents.get(child_id)
                if child is None or (exclude_system and child.is_system_agent):
                    continue
                rows.append((_DbAgent.from_config(child), enabled))
            return _Result(rows=rows)
        if "SELECT parent_id, child_id FROM agent_subagents" in sql:
            return _Result(rows=[edge for edge, enabled in self.edges.items() if enabled])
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
        if "INSERT INTO agent_subagents" in sql:
            edge = (params["parent_id"], params["child_id"])
            self.inserted_edges.append(edge)
            self.edges[edge] = True
            return _Result(rowcount=1)
        if "UPDATE agent_subagents" in sql:
            edge = (params["parent_id"], params["child_id"])
            if edge not in self.edges:
                return _Result(rowcount=0)
            self.edges[edge] = bool(params["enabled"])
            return _Result(rowcount=1)
        if "UPDATE agents SET sub_agent_count" in sql:
            self.count_refreshes.append(params["parent_id"])
            return _Result(rowcount=1)
        return _Result()

    async def commit(self):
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
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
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
        self.active_tools: dict[str, set[str]] = {}
        self.active_tool_names: set[str] = {"kept_tool", "new_tool", "old_tool", "stale_db_tool"}
        self.replaced_tool_assignments: list[tuple[str, list[str]]] = []
        self.active_knowledge_bases: dict[str, set[str]] = {}
        self.active_skill_ids: set[str] = set()
        self.active_artifact_ids: set[str] = set()
        self.active_skills: dict[str, set[str]] = {}
        self.active_artifacts: dict[str, set[str]] = {}
        self.assigned_tools: list[tuple[str, str]] = []
        self.unassigned_tools: list[tuple[str, str]] = []
        self.assigned_knowledge_bases: list[tuple[str, str]] = []
        self.unassigned_knowledge_bases: list[tuple[str, str]] = []
        self.assigned_skills: list[tuple[str, str]] = []
        self.unassigned_skills: list[tuple[str, str]] = []
        self.assigned_artifacts: list[tuple[str, str]] = []
        self.unassigned_artifacts: list[tuple[str, str]] = []
        self.fail_assign_tool_name: str | None = None
        self.get_agent_calls: list[str] = []

    def async_session_factory(self):
        return _SessionContext(self.session)

    async def get_agent(self, agent_id: str):
        self.get_agent_calls.append(agent_id)
        return self.agents.get(agent_id)

    async def update_agent(self, agent_id: str, updates: dict[str, Any]):
        self.updates.append((agent_id, updates))
        agent = self.agents.get(agent_id)
        if agent is None:
            return None
        return agent.model_copy(update=updates)

    async def create_agent(self, agent_config: AgentConfig):
        self.agents[agent_config.id] = agent_config
        return agent_config

    async def delete_agent(self, agent_id: str):
        self.deleted_agents.append(agent_id)
        existed = self.agents.pop(agent_id, None) is not None
        self.session.edges = {edge: enabled for edge, enabled in self.session.edges.items() if agent_id not in edge}
        return existed

    async def assign_tool_to_agent(self, agent_id: str, tool_name: str):
        if tool_name == self.fail_assign_tool_name:
            raise RuntimeError(f"failed to assign {tool_name}")
        self.assigned_tools.append((agent_id, tool_name))
        self.active_tools.setdefault(agent_id, set()).add(tool_name)
        return True

    async def unassign_tool_from_agent(self, agent_id: str, tool_name: str):
        self.unassigned_tools.append((agent_id, tool_name))
        self.active_tools.setdefault(agent_id, set()).discard(tool_name)
        return True

    async def replace_agent_tool_assignments(self, agent_id: str, tool_names: list[str]):
        if self.fail_assign_tool_name in tool_names:
            raise RuntimeError(f"failed to assign {self.fail_assign_tool_name}")
        desired_names = list(dict.fromkeys(tool_names))
        self.replaced_tool_assignments.append((agent_id, desired_names))
        self.active_tools[agent_id] = set(desired_names)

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


def _agent(agent_id: str, name: str) -> AgentConfig:
    return AgentConfig(id=agent_id, name=name)


@pytest.fixture
def fake_database(monkeypatch):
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
    return db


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


async def test_would_create_cycle_detects_descendant_path(fake_database):
    assert await SubAgentService.would_create_cycle("a", "b") is True
    assert await SubAgentService.would_create_cycle("parent", "parent") is True
    assert await SubAgentService.would_create_cycle("parent", "a") is False


async def test_create_agent_relationship_rejects_cycles(fake_database):
    with pytest.raises(ValueError, match="cycle"):
        await SubAgentService._create_agent_relationship("a", "b")

    assert ("a", "b") not in fake_database.session.inserted_edges


async def test_create_agent_relationship_locks_before_cycle_check(fake_database):
    """The advisory lock must be taken before the graph is read, so concurrent
    opposing inserts serialize and the second observes the first's edge."""
    await SubAgentService._create_agent_relationship("parent", "a")

    executed = fake_database.session.executed_sql
    lock_index = next(i for i, sql in enumerate(executed) if "pg_advisory_xact_lock" in sql)
    read_index = next(i for i, sql in enumerate(executed) if "SELECT parent_id, child_id FROM agent_subagents" in sql)
    insert_index = next(i for i, sql in enumerate(executed) if "INSERT INTO agent_subagents" in sql)
    assert lock_index < read_index < insert_index


async def test_create_agent_relationship_uses_order_independent_lock_key(fake_database):
    """A->B and B->A must hash to the same advisory-lock key to serialize."""
    assert SubAgentService._cycle_lock_key("a", "b") == SubAgentService._cycle_lock_key("b", "a")


async def test_create_agent_relationship_rejects_cycle_from_concurrent_edge(fake_database):
    """Second inserter observing the first's edge (within the locked transaction)
    must reject the opposing edge as a cycle rather than persist it."""
    await SubAgentService._create_agent_relationship("parent", "a")
    assert ("parent", "a") in fake_database.session.inserted_edges

    with pytest.raises(ValueError, match="cycle"):
        await SubAgentService._create_agent_relationship("a", "parent")

    assert ("a", "parent") not in fake_database.session.inserted_edges


async def test_set_relationship_enabled_filters_relationship_after_disable(fake_database):
    assert await SubAgentService.set_relationship_enabled("parent", "child", False) is True
    assert fake_database.session.edges[("parent", "child")] is False
    assert await SubAgentService.relationship_exists("parent", "child") is False
    assert await SubAgentService.relationship_exists("parent", "child", include_disabled=True) is True
    assert await SubAgentService.get_relationship_enabled("parent", "child") is False
    assert fake_database.session.count_refreshes == ["parent"]


async def test_delete_sub_agent_refreshes_parent_count(fake_database):
    assert await SubAgentService.delete_sub_agent("user_child", parent_agent_id="parent") is True

    assert fake_database.deleted_agents == ["user_child"]
    assert fake_database.session.count_refreshes == ["parent"]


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
        llm_config={**DEFAULT_TOOL_LLM_CONFIG, "model": "xai/grok-4", "temperature": 0.2, "max_tokens": 9000},
    )

    await SubAgentService.update_sub_agent("user_child", {"llm_config": {"temperature": 0.8}})

    _, updates = fake_database.updates[0]
    assert updates["llm_config"]["model"] == "xai/grok-4"
    assert updates["llm_config"]["temperature"] == 0.8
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


async def test_update_sub_agent_syncs_tool_assignment_rows(fake_database):
    fake_database.active_tools["user_child"] = {"kept_tool", "old_tool", "stale_db_tool"}
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        metadata={"tool_assignments": ["kept_tool", "old_tool"], "label": "Old Label"},
    )

    await SubAgentService.update_sub_agent(
        "user_child",
        {"label": "New Label", "tool_assignments": ["kept_tool", "new_tool"]},
    )

    _, updates = fake_database.updates[0]
    assert updates["metadata"]["tool_assignments"] == ["kept_tool", "new_tool"]
    assert updates["metadata"]["label"] == "New Label"
    assert updates["tool_count"] == 2
    assert fake_database.replaced_tool_assignments == [("user_child", ["kept_tool", "new_tool"])]


async def test_update_sub_agent_syncs_skill_and_artifact_assignment_rows(fake_database):
    old_skill_id = str(uuid.uuid4())
    new_skill_id = str(uuid.uuid4())
    old_artifact_id = str(uuid.uuid4())
    new_artifact_id = str(uuid.uuid4())
    fake_database.active_skill_ids.add(new_skill_id)
    fake_database.active_artifact_ids.add(new_artifact_id)
    fake_database.active_tools["user_child"] = {"old_tool"}
    fake_database.active_skills["user_child"] = {old_skill_id}
    fake_database.active_artifacts["user_child"] = {old_artifact_id}
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        metadata={
            "tool_assignments": ["old_tool"],
            "skill_ids": [old_skill_id],
            "artifact_ids": [old_artifact_id],
        },
    )

    await SubAgentService.update_sub_agent(
        "user_child",
        {
            "tool_assignments": [],
            "skill_ids": [new_skill_id],
            "artifact_ids": [new_artifact_id],
        },
    )

    _, updates = fake_database.updates[0]
    assert updates["metadata"]["tool_assignments"] == []
    assert updates["metadata"]["skill_ids"] == [new_skill_id]
    assert updates["metadata"]["artifact_ids"] == [new_artifact_id]
    assert updates["tool_count"] == 0
    assert fake_database.replaced_tool_assignments == [("user_child", [])]
    assert fake_database.assigned_skills == [("user_child", new_skill_id)]
    assert fake_database.unassigned_skills == [("user_child", old_skill_id)]
    assert fake_database.assigned_artifacts == [("user_child", new_artifact_id)]
    assert fake_database.unassigned_artifacts == [("user_child", old_artifact_id)]


async def test_update_sub_agent_persists_dispatch_approval_in_metadata(fake_database):
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        metadata={"tool_assignments": ["kept_tool"], "color": "blue", "label": "Old Label"},
    )

    await SubAgentService.update_sub_agent("user_child", {"label": "", "require_approval": True})

    _, updates = fake_database.updates[0]
    assert updates["metadata"] == {
        "tool_assignments": ["kept_tool"],
        "color": "blue",
        "require_approval": True,
    }


async def test_update_sub_agent_restores_metadata_when_tool_row_sync_fails(fake_database):
    fake_database.fail_assign_tool_name = "new_tool"
    fake_database.active_tools["user_child"] = {"kept_tool", "old_tool"}
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        is_system_agent=False,
        metadata={"tool_assignments": ["kept_tool", "old_tool"], "color": "blue"},
    )

    with pytest.raises(RuntimeError, match="failed to assign new_tool"):
        await SubAgentService.update_sub_agent("user_child", {"tool_assignments": ["kept_tool", "new_tool"]})

    assert fake_database.updates[0][1]["metadata"] == {
        "tool_assignments": ["kept_tool", "new_tool"],
        "color": "blue",
    }
    assert fake_database.updates[1][1]["metadata"] == {
        "tool_assignments": ["kept_tool", "old_tool"],
        "color": "blue",
    }
    assert fake_database.updates[1][1]["tool_count"] == 2


@pytest.mark.asyncio
async def test_create_sub_agent_activates_initial_tool_assignment_rows(fake_database):
    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="New Child",
        description="Created by the UI",
        label="Research Helper",
        require_approval=True,
        tool_assignments=["kept_tool", "new_tool"],
    )

    assert created.name == "New Child"
    assert created.label == "Research Helper"
    assert created.metadata["tool_assignments"] == ["kept_tool", "new_tool"]
    assert created.metadata["label"] == "Research Helper"
    assert created.metadata["require_approval"] is True
    assert fake_database.replaced_tool_assignments == [(created.id, ["kept_tool", "new_tool"])]


@pytest.mark.parametrize(
    ("tool_names", "message"),
    [
        (["kept_tool", "kept_tool"], "Duplicate tool assignment name"),
        ([""], "must be a non-empty string"),
        (["   "], "must be a non-empty string"),
        ([" kept_tool"], "must match the catalog name exactly"),
        (["kept_tool "], "must match the catalog name exactly"),
    ],
)
async def test_create_sub_agent_rejects_non_exact_tool_assignments_without_writes(
    fake_database,
    tool_names: list[str],
    message: str,
) -> None:
    original_agent_ids = set(fake_database.agents)

    with pytest.raises(InvalidToolAssignmentsError, match=message):
        await SubAgentService.create_sub_agent(
            parent_agent_id="parent",
            user_id="user-1",
            name="Invalid Tool Child",
            description="Must fail before persistence.",
            tool_assignments=tool_names,
        )

    assert set(fake_database.agents) == original_agent_ids
    assert fake_database.replaced_tool_assignments == []


@pytest.mark.asyncio
async def test_create_sub_agent_with_empty_resources_creates_no_assignment_rows(fake_database):
    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="Empty Child",
        description="Created by the UI with default settings",
        tool_assignments=[],
        knowledge_bases=[],
        skill_ids=[],
        artifact_ids=[],
    )

    assert created.metadata["tool_assignments"] == []
    assert created.metadata["skill_ids"] == []
    assert created.metadata["artifact_ids"] == []
    assert fake_database.replaced_tool_assignments == [(created.id, [])]
    assert fake_database.assigned_knowledge_bases == []
    assert fake_database.assigned_skills == []
    assert fake_database.assigned_artifacts == []


@pytest.mark.asyncio
async def test_create_sub_agent_assigns_selected_skills_and_artifacts(fake_database):
    skill_id = str(uuid.uuid4())
    artifact_id = str(uuid.uuid4())
    fake_database.active_skill_ids.add(skill_id)
    fake_database.active_artifact_ids.add(artifact_id)

    created = await SubAgentService.create_sub_agent(
        parent_agent_id="parent",
        user_id="user-1",
        name="Resource Child",
        description="Created by the UI with selected resources",
        skill_ids=[skill_id, skill_id],
        artifact_ids=[artifact_id, artifact_id],
    )

    assert created.metadata["skill_ids"] == [skill_id]
    assert created.metadata["artifact_ids"] == [artifact_id]
    assert fake_database.assigned_skills == [(created.id, skill_id)]
    assert fake_database.assigned_artifacts == [(created.id, artifact_id)]

"""Tests for sub-agent relationship validation helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from config.settings import DEFAULT_TOOL_LLM_CONFIG
from framework.models.agent_models import AgentConfig
from framework.services.subagent_service import SubAgentService

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, rows: list[tuple[str, str]] | None = None, exists: bool = False):
        self._rows = rows or []
        self._exists = exists

    def first(self):
        return (1,) if self._exists else None

    def fetchall(self):
        return self._rows


@dataclass
class _FakeSession:
    edges: set[tuple[str, str]]
    inserted_edges: list[tuple[str, str]]

    async def execute(self, statement: Any, params: dict[str, Any] | None = None):
        sql = str(statement)
        if "SELECT parent_id, child_id FROM agent_subagents" in sql:
            return _Result(rows=list(self.edges))
        if "SELECT 1 FROM agent_subagents" in sql:
            edge = (params["parent_id"], params["child_id"])
            return _Result(exists=edge in self.edges)
        if "INSERT INTO agent_subagents" in sql:
            edge = (params["parent_id"], params["child_id"])
            self.inserted_edges.append(edge)
            self.edges.add(edge)
            return _Result()
        return _Result()

    async def commit(self):
        return None


class _SessionContext:
    def __init__(self, session: _FakeSession):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeDB:
    def __init__(self, agents: dict[str, AgentConfig], edges: set[tuple[str, str]]):
        self.agents = agents
        self.session = _FakeSession(edges=edges, inserted_edges=[])
        self.updates: list[tuple[str, dict[str, Any]]] = []

    def async_session_factory(self):
        return _SessionContext(self.session)

    async def get_agent(self, agent_id: str):
        return self.agents.get(agent_id)

    async def update_agent(self, agent_id: str, updates: dict[str, Any]):
        self.updates.append((agent_id, updates))
        agent = self.agents.get(agent_id)
        if agent is None:
            return None
        return agent.model_copy(update=updates)


def _agent(agent_id: str, name: str) -> AgentConfig:
    return AgentConfig(id=agent_id, name=name)


@pytest.fixture
def fake_database(monkeypatch):
    db = _FakeDB(
        agents={
            "parent": _agent("parent", "Parent"),
            "child": _agent("child", "Child"),
            "a": _agent("a", "A"),
            "b": _agent("b", "B"),
            "c": _agent("c", "C"),
        },
        edges={("parent", "child"), ("b", "c"), ("c", "a")},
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


async def test_would_create_cycle_detects_descendant_path(fake_database):
    assert await SubAgentService.would_create_cycle("a", "b") is True
    assert await SubAgentService.would_create_cycle("parent", "parent") is True
    assert await SubAgentService.would_create_cycle("parent", "a") is False


async def test_create_agent_relationship_rejects_cycles(fake_database):
    with pytest.raises(ValueError, match="cycle"):
        await SubAgentService._create_agent_relationship("a", "b")

    assert ("a", "b") not in fake_database.session.inserted_edges


async def test_update_sub_agent_rejects_invalid_llm_config(fake_database):
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        implementation_type="user",
    )

    with pytest.raises(ValueError, match="Unsupported llm_config.model 'null'"):
        await SubAgentService.update_sub_agent("user_child", {"llm_config": {"model": "null"}})

    assert fake_database.updates == []


async def test_update_sub_agent_preserves_existing_model_for_partial_llm_config(fake_database):
    fake_database.agents["user_child"] = AgentConfig(
        id="user_child",
        name="UserChild",
        implementation_type="user",
        llm_config={**DEFAULT_TOOL_LLM_CONFIG, "model": "xai/grok-4", "temperature": 0.2},
    )

    await SubAgentService.update_sub_agent("user_child", {"llm_config": {"temperature": 0.8}})

    _, updates = fake_database.updates[0]
    assert updates["llm_config"]["model"] == "xai/grok-4"
    assert updates["llm_config"]["temperature"] == 0.8
    assert updates["llm_config"]["max_tokens"] == DEFAULT_TOOL_LLM_CONFIG["max_tokens"]

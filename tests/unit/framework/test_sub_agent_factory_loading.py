"""Tests for database-backed sub-agent loading."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from framework.agents.agent_factory import AgentFactory
from framework.models.agent_models import AgentConfig

pytestmark = pytest.mark.unit


class _Result:
    def __init__(self, rows: list[tuple[str]] | None = None):
        self._rows = rows or []

    def fetchall(self):
        return self._rows


class _FakeSession:
    def __init__(self, relationships: dict[str, list[str]]):
        self.relationships = relationships
        self.params_seen: list[dict[str, Any]] = []

    async def execute(self, statement: Any, params: dict[str, Any] | None = None):
        self.params_seen.append(params or {})
        sql = str(statement)
        if "FROM agent_subagents" in sql:
            return _Result(rows=[(child_id,) for child_id in self.relationships.get(params["parent_id"], [])])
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
                implementation_type="user",
                metadata={},
            ),
            "child": AgentConfig(
                id="child",
                name="Child",
                implementation_type="user",
                metadata={},
            ),
        }
        self.session = _FakeSession(relationships={"parent": ["child"], "child": []})

    def async_session_factory(self):
        return _SessionContext(self.session)

    async def get_agent(self, agent_id: str):
        return self.agents.get(agent_id)

    async def get_agent_tool_configs(self, agent_id: str):
        return {}


async def test_user_created_agent_loads_child_sub_agents_and_reuses_eager_instance(monkeypatch):
    db = _FakeDB()

    async def _get_database():
        return db

    monkeypatch.setattr("framework.agents.agent_factory.get_database", _get_database)

    parent = await AgentFactory.create_from_db("parent")

    assert parent.list_sub_agent_ids() == ["child"]
    assert parent.list_sub_agents() == ["Child"]

    eager_child = parent.tool_manager.get_tool_by_id("child")
    lazy_child = await parent.get_sub_agent("child")

    assert eager_child is not None
    assert lazy_child is eager_child
    assert lazy_child._db_agent_id == "child"


async def test_failed_sub_agent_load_does_not_skip_siblings(monkeypatch):
    """One failing sub-agent load must not abort registration of the rest.

    Regression for the bug where the gather() result loop re-raised on the
    first exception, leaving the parent agent without any of its other
    successfully-loaded children.
    """
    db = _FakeDB()
    db.agents["good_child"] = AgentConfig(
        id="good_child",
        name="GoodChild",
        implementation_type="user",
        metadata={},
    )
    db.agents["bad_child"] = AgentConfig(
        id="bad_child",
        name="BadChild",
        implementation_type="user",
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

    monkeypatch.setattr("framework.agents.agent_factory.get_database", _get_database)

    original_create_from_db = AgentFactory.create_from_db

    async def _patched_create_from_db(agent_id: str, *args, **kwargs):
        if agent_id == "bad_child":
            raise RuntimeError("simulated load failure")
        return await original_create_from_db(agent_id, *args, **kwargs)

    monkeypatch.setattr(AgentFactory, "create_from_db", staticmethod(_patched_create_from_db))

    # Loading ``parent`` triggers ``_load_sub_agents`` which gathers the two children.
    parent = await original_create_from_db("parent")

    # The good child must be registered; the bad child is logged and skipped.
    assert parent.tool_manager.get_tool_by_id("good_child") is not None
    assert parent.tool_manager.get_tool_by_id("bad_child") is None
    assert "good_child" in parent.list_sub_agent_ids()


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
            implementation_type="user",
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

    monkeypatch.setattr("framework.agents.agent_factory.get_database", _get_database)

    original_build_from_db = AgentFactory._build_from_db
    build_counts: dict[str, int] = {}

    async def _counting_build_from_db(agent_id: str, *args, **kwargs):
        # ``_build_from_db`` is the real construction path; ``create_from_db``
        # is the de-dup wrapper that may be *called* many times but must only
        # let one construction through per id per tree.
        build_counts[agent_id] = build_counts.get(agent_id, 0) + 1
        return await original_build_from_db(agent_id, *args, **kwargs)

    monkeypatch.setattr(AgentFactory, "_build_from_db", staticmethod(_counting_build_from_db))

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
    build_counts: dict[str, int] = {}
    built_agent = object()

    async def _slow_build_from_db(agent_id: str, *args, **kwargs):
        build_counts[agent_id] = build_counts.get(agent_id, 0) + 1
        started.set()
        await release.wait()
        return built_agent

    monkeypatch.setattr(AgentFactory, "_build_from_db", staticmethod(_slow_build_from_db))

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
    assert await second is built_agent
    assert build_counts == {"shared": 1}

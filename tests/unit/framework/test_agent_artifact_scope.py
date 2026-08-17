from __future__ import annotations

import pytest

from framework.agents.agent import Agent
from framework.execution.runtime_context import RuntimeContext


@pytest.mark.asyncio
async def test_resolve_allowed_artifact_types_passes_the_bound_tenant_and_request_scope(monkeypatch):
    """The tenant half of the cache key comes from the DB-routing context var.

    Passing anything else — or nothing — would let one tenant's cached entry
    answer another tenant's turn, because ``agent_id`` alone is not unique
    across tenant databases.
    """
    agent = Agent(name="ScopedAgent")
    agent._db_agent_id = "agent-db-123"
    observed: dict[str, object] = {}

    async def fake_get_database():
        return "db"

    async def fake_list_artifact_names(*, db, tenant_id, agent_id: str, scope: list[str] | None):
        observed.update({"db": db, "tenant_id": tenant_id, "agent_id": agent_id, "scope": scope})
        return frozenset({"report"})

    monkeypatch.setattr("framework.agents.agent.get_database", fake_get_database)
    monkeypatch.setattr("framework.agents.agent.get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr("framework.agents.agent.list_artifact_names", fake_list_artifact_names)

    allowed = await agent._resolve_allowed_artifact_types(RuntimeContext(artifacts=["artifact-report"]))

    assert allowed == frozenset({"report"})
    assert observed == {
        "db": "db",
        "tenant_id": "tenant-a",
        "agent_id": "agent-db-123",
        "scope": ["artifact-report"],
    }


@pytest.mark.asyncio
async def test_resolve_allowed_artifact_types_excludes_non_llm_authored_types(monkeypatch):
    non_llm_authored_types = {
        "draft_plan",
        "model_council",
        "model_election",
        "podcast_episode",
        "python_execution_result",
    }

    agent = Agent(name="ScopedAgent")
    agent._db_agent_id = "agent-db-123"

    async def fake_get_database():
        return "db"

    async def fake_list_artifact_names(*, db, tenant_id, agent_id: str, scope: list[str] | None):
        return frozenset({"report", *non_llm_authored_types})

    monkeypatch.setattr("framework.agents.agent.get_database", fake_get_database)
    monkeypatch.setattr("framework.agents.agent.get_current_tenant", lambda: "tenant-a")
    monkeypatch.setattr("framework.agents.agent.list_artifact_names", fake_list_artifact_names)
    monkeypatch.setattr("framework.agents.agent.is_llm_authored_artifact_type", lambda name: name == "report")

    allowed = await agent._resolve_allowed_artifact_types(RuntimeContext())

    assert allowed == frozenset({"report"})
    assert not (allowed & non_llm_authored_types)


@pytest.mark.asyncio
async def test_resolve_allowed_artifact_types_preserves_legacy_mode_without_db_agent_id(monkeypatch):
    agent = Agent(name="RuntimeOnlyAgent")

    async def fail_list_artifact_names(**_kwargs):
        raise AssertionError("list_artifact_names should not run without a DB agent id")

    monkeypatch.setattr("framework.agents.agent.list_artifact_names", fail_list_artifact_names)

    assert await agent._resolve_allowed_artifact_types(RuntimeContext()) is None

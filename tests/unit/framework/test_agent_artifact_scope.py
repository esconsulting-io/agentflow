from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.agents.agent import Agent
from framework.execution.runtime_context import RuntimeContext


@pytest.mark.asyncio
async def test_resolve_allowed_artifact_types_uses_the_tenant_database_and_request_scope(monkeypatch):
    """Dependency resolution receives the tenant-routed database and explicit scope."""
    agent = Agent(name="ScopedAgent")
    agent._db_agent_id = "agent-db-123"
    observed: dict[str, object] = {}

    async def fake_get_database():
        return "db"

    async def fake_list_runtime_artifacts(*, db, agent_id: str, scope: list[str] | None):
        observed.update({"db": db, "agent_id": agent_id, "scope": scope})
        return [SimpleNamespace(name="report")]

    monkeypatch.setattr("framework.agents.agent.get_database", fake_get_database)
    monkeypatch.setattr("framework.agents.agent.list_runtime_artifacts", fake_list_runtime_artifacts)

    allowed = await agent._resolve_allowed_artifact_types(RuntimeContext(artifacts=["artifact-report"]))

    assert allowed == frozenset({"report"})
    assert observed == {
        "db": "db",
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

    async def fake_list_runtime_artifacts(*, db, agent_id: str, scope: list[str] | None):
        return [SimpleNamespace(name=name) for name in {"report", *non_llm_authored_types}]

    monkeypatch.setattr("framework.agents.agent.get_database", fake_get_database)
    monkeypatch.setattr("framework.agents.agent.list_runtime_artifacts", fake_list_runtime_artifacts)
    monkeypatch.setattr("framework.agents.agent.is_llm_authored_artifact_type", lambda name: name == "report")

    allowed = await agent._resolve_allowed_artifact_types(RuntimeContext())

    assert allowed == frozenset({"report"})
    assert not (allowed & non_llm_authored_types)


@pytest.mark.asyncio
async def test_resolve_allowed_artifact_types_preserves_legacy_mode_without_db_agent_id(monkeypatch):
    agent = Agent(name="RuntimeOnlyAgent")

    async def fail_list_runtime_artifacts(**_kwargs):
        raise AssertionError("list_runtime_artifacts should not run without a DB agent id")

    monkeypatch.setattr("framework.agents.agent.list_runtime_artifacts", fail_list_runtime_artifacts)

    assert await agent._resolve_allowed_artifact_types(RuntimeContext()) is None

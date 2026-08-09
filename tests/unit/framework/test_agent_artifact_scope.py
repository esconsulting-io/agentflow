from __future__ import annotations

import pytest

from framework.agents.agent import Agent
from framework.artifacts import Artifact
from framework.execution.runtime_context import RuntimeContext


def _artifact(
    artifact_id: str,
    name: str,
) -> Artifact:
    return Artifact(
        id=artifact_id,
        name=name,
        description=f"{name} artifact",
        label=name,
        icon="article",
        body="",
        default_status="Done",
        in_progress_status="Working",
    )


@pytest.mark.asyncio
async def test_resolve_allowed_artifact_types_uses_agent_catalog_and_request_scope(monkeypatch):
    agent = Agent(name="ScopedAgent")
    agent._db_agent_id = "agent-db-123"
    observed: dict[str, object] = {}

    async def fake_get_database():
        return "db"

    async def fake_list_artifacts(*, db, agent_id: str, scope: list[str] | None):
        observed.update({"db": db, "agent_id": agent_id, "scope": scope})
        return [_artifact("artifact-report", "report")]

    monkeypatch.setattr("framework.agents.agent.get_database", fake_get_database)
    monkeypatch.setattr("framework.agents.agent.list_artifacts", fake_list_artifacts)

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
        "automation",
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

    async def fake_list_artifacts(*, db, agent_id: str, scope: list[str] | None):
        return [
            _artifact("artifact-report", "report"),
            *(_artifact(f"artifact-{name}", name) for name in sorted(non_llm_authored_types)),
        ]

    monkeypatch.setattr("framework.agents.agent.get_database", fake_get_database)
    monkeypatch.setattr("framework.agents.agent.list_artifacts", fake_list_artifacts)

    allowed = await agent._resolve_allowed_artifact_types(RuntimeContext())

    assert allowed == frozenset({"report"})
    assert not (allowed & non_llm_authored_types)


@pytest.mark.asyncio
async def test_resolve_allowed_artifact_types_preserves_legacy_mode_without_db_agent_id(monkeypatch):
    agent = Agent(name="RuntimeOnlyAgent")

    async def fail_list_artifacts(**_kwargs):
        raise AssertionError("list_artifacts should not run without a DB agent id")

    monkeypatch.setattr("framework.agents.agent.list_artifacts", fail_list_artifacts)

    assert await agent._resolve_allowed_artifact_types(RuntimeContext()) is None

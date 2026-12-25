"""The agent MCP read tools: ``get_prompt`` authority and ``list_skills`` file listings."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from agentflow_core.app.endpoints import prompts, shared
from agentflow_core.app.endpoints.shared import RenderedPromptBlock
from agentflow_core.app.mcp_server import tools
from agentflow_core.app.mcp_server.context import AgentMcpRequestContext
from agentflow_core.settings import run_preferences
from agentflow_core.skills import skill as skill_module
from agentflow_core.skills.skill import SkillFileEntry
from tests.utils.principal_fakes import principal_namespace


def _context(*, is_tenant_admin: bool) -> AgentMcpRequestContext:
    return AgentMcpRequestContext(
        tenant="acme",
        agent_id="agent-1",
        agent=SimpleNamespace(name="Sales Agent"),
        principal=principal_namespace(user_id="user-1", principal_kind="user"),
        is_tenant_admin=is_tenant_admin,
        exposure=SimpleNamespace(enabled_tools=("get_prompt",)),
        grant_id="grant-1",
        grant_user_id="user-1",
        client_id="client",
        resource="https://api.agentflow.test/mcp/x/agx_x",
        granted_scopes=frozenset({"agentflow:read"}),
        available_tool_names=frozenset(),
    )


@pytest.mark.parametrize("is_tenant_admin", [False, True])
async def test_get_prompt_renders_with_the_callers_authority(monkeypatch, is_tenant_admin: bool) -> None:
    calls: list[dict[str, Any]] = []
    agent = object()

    async def preview(request, **kwargs):
        calls.append({"request": request, **kwargs})
        return SimpleNamespace(
            system_prompt="You are the sales agent.",
            rendered_blocks=[RenderedPromptBlock(block_id="role", body="You are the sales agent.")],
        )

    async def get_agent(agent_id: str):
        assert agent_id == "agent-1"
        return agent

    async def user_settings(user_id: str) -> dict[str, Any]:
        assert user_id == "user-1"
        return {"capabilities": {"memoryEnabled": True}}

    monkeypatch.setattr(prompts, "preview_system_prompt_for_agent", preview)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.preview_system_prompt_for_agent", preview)
    monkeypatch.setattr(shared, "get_agent_by_id", get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.get_agent_by_id", get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.routes.get_agent_by_id", get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.routes.get_agent_by_id", get_agent)
    monkeypatch.setattr(run_preferences, "load_user_settings", user_settings)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.load_user_settings", user_settings)

    result = await tools._get_prompt(_context(is_tenant_admin=is_tenant_admin), {})

    assert result == {
        "agent_id": "agent-1",
        "agent_name": "Sales Agent",
        "system_prompt": "You are the sales agent.",
        "blocks": [{"block_id": "role", "content": "You are the sales agent."}],
    }
    [call] = calls
    assert call["is_tenant_admin"] is is_tenant_admin
    assert call["agent"] is agent
    assert call["credentials"] is None
    assert call["request"].message == ""


async def test_list_skills_lists_each_skills_support_file_paths(monkeypatch) -> None:
    skills = [
        SimpleNamespace(id="s1", name="pricing", description="Price quotes.", tags=("sales",)),
        SimpleNamespace(id="s2", name="brand", description="Brand voice.", tags=()),
    ]

    async def available(_context):
        return skills

    async def file_entries(_db, skill_ids):
        assert skill_ids == ["s1", "s2"]
        return {"s1": [SkillFileEntry(path="tables/rates.csv", size=120)]}

    async def database():
        return object()

    monkeypatch.setattr(tools, "available_skills", available)
    monkeypatch.setattr(skill_module, "list_skill_file_entries", file_entries)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.list_skill_file_entries", file_entries)
    monkeypatch.setattr("agentflow_core.database.connection.get_database", database)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.get_database", database)

    result = await tools._list_skills(_context(is_tenant_admin=False), {})

    assert result == {
        "skills": [
            {"name": "pricing", "description": "Price quotes.", "tags": ["sales"], "files": ["tables/rates.csv"]},
            {"name": "brand", "description": "Brand voice.", "tags": [], "files": []},
        ]
    }

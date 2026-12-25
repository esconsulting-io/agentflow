"""Chat-only members: which tools their turns are offered, and that naming another one does not run it."""

import pytest

from agentflow_core.agents.agent import Agent
from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import clear_context, current_auth_principal
from agentflow_core.database.connection import tenant_context
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.executable import EventType
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.fixture(autouse=True)
def _listed_tenant(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS", frozenset({"contoso"}))
    clear_context()
    yield
    clear_context()


def _act_as(tenant: str, *scopes: str) -> None:
    current_auth_principal.set(
        authenticated_principal_fixture(user_id="user", tenant_name=tenant, token_scopes=tuple(scopes))
    )


def _tools(executed: list[str]) -> list[Tool]:
    def tool(name: str, source: str) -> Tool:
        async def probe() -> str:
            executed.append(name)
            return "ok"

        return Tool(name=name, description="probe", func=probe, source=source)

    # An unlisted ``system`` tool is what a new bundled tool or an extension's tool looks like.
    return [tool("calculator", "system"), tool("fetch_probe", "system"), tool("admin_probe", "custom")]


async def _run(tool: Tool) -> None:
    events = [event async for event in tool.run(input="{}", runtime=build_tool_runtime_context(call_id="call"))]
    assert any(event.type == EventType.END for event in events)


async def test_an_unlisted_bundled_tool_is_neither_offered_to_nor_run_for_a_chat_only_member() -> None:
    executed: list[str] = []
    listed, unlisted, custom = tools = _tools(executed)
    agent = Agent(name="ChatOnlyAgent", description="d", llm_config={"model": "openai/gpt-5.4-mini"})
    for tool in tools:
        agent.tool_manager.register_tool(tool)

    def offered() -> set[str]:
        definitions = agent._resolve_selected_tool_definitions(
            [tool.name for tool in tools], request_context=RuntimeContext(memory_enabled=True)
        )
        return {definition["function"]["name"] for definition in definitions}

    _act_as("contoso", "agentflow:conversations")
    assert offered() == {"calculator", "admin_probe"}
    await _run(listed)
    await _run(custom)
    with pytest.raises(ToolExecutionError) as refused:
        await _run(unlisted)
    assert refused.value.error_type == "TOOL_UNAVAILABLE_TO_CHAT_ONLY_MEMBER"
    assert executed == ["calculator", "admin_probe"]

    for tenant, scope in (("contoso", "agentflow:admin"), ("fabrikam", "agentflow:conversations")):
        _act_as(tenant, scope)
        assert offered() == {"calculator", "fetch_probe", "admin_probe"}
        await _run(unlisted)
    assert executed == ["calculator", "admin_probe", "fetch_probe", "fetch_probe"]


async def test_a_run_without_a_bound_principal_is_limited_in_a_listed_tenant() -> None:
    """Fails if background work that lost its principal could use every tool."""
    executed: list[str] = []
    unlisted = _tools(executed)[1]
    async with tenant_context("contoso"):
        with pytest.raises(ToolExecutionError):
            await _run(unlisted)
    async with tenant_context("fabrikam"):
        await _run(unlisted)
    assert executed == ["fetch_probe"]

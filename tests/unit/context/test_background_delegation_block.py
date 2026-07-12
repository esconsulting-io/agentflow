import sys

import pytest

from framework.context.tool_context import clear_context
import framework.prompts  # noqa: F401 — trigger content discovery  # pyright: ignore[reportUnusedImport]
from framework.prompts.block_registry import PromptBlockEmpty, PromptContext, prompt_block_registry
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

background_delegation_mod = sys.modules["_prompts.background_delegation"]

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _clean_context():  # pyright: ignore[reportUnusedFunction]
    clear_context()
    yield
    clear_context()


def _prompt_context(agent_name: str = "MainAgent") -> PromptContext:
    return PromptContext(agent_name=agent_name)


def _assign_background_tool(monkeypatch, *, assigned: bool = True) -> None:
    from framework.registry import tool_registry

    async def effective_tools(_agent_name: str):
        return [type("Tool", (), {"name": "get_sub_agent_progress"})()] if assigned else []

    monkeypatch.setattr(tool_registry, "get_effective_tools_for_agent", effective_tools)


async def test_block_self_filters_at_render_time():
    reg = prompt_block_registry.get_block("background_delegation")
    assert reg is not None
    assert reg.agents == []
    assert reg.builder is not None


async def test_omitted_when_no_tenant_or_user(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render(_prompt_context())


async def test_omitted_when_no_internal_token(monkeypatch):
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    monkeypatch.setattr(
        "framework.services.graphql_client._get_local_api_env_path",
        lambda: None,
    )
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render(_prompt_context())


async def test_present_when_tenant_user_and_token(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    result = await background_delegation_mod.render(_prompt_context())
    assert "blocking by default" in result
    assert "get_sub_agent_progress" in result
    assert "message_sub_agent" in result
    assert "background work is the only outstanding work" in result
    assert "do not call sleep, schedule a heartbeat, or re-dispatch" in result
    assert "result is persisted and a completion follow-up wakes you automatically" in result
    assert "if the user returns before that follow-up appears" in result


async def test_present_without_explicit_prompt_context(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))

    result = await background_delegation_mod.render()

    assert "blocking by default" in result


async def test_omitted_when_background_tools_not_assigned_to_agent(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch, assigned=False)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))

    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render(_prompt_context("OtherAgent"))

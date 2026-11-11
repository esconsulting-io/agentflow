import sys
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_tools
import framework.prompts  # noqa: F401 — trigger content discovery  # pyright: ignore[reportUnusedImport]
from framework.prompts.block_registry import (
    PromptBlockEmpty,
    SkipPromptBlockCache,
    prompt_block_registry,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

background_delegation_mod = sys.modules["_prompts.background_delegation"]

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _clean_context():  # pyright: ignore[reportUnusedFunction]
    clear_context()
    yield
    clear_context()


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
        await background_delegation_mod.render()


async def test_omitted_when_no_internal_token(monkeypatch):
    monkeypatch.delenv("INTERNAL_API_TOKEN", raising=False)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render()


async def test_present_when_tenant_user_token_and_tool_bound(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    set_tools(["get_sub_agent_progress", "message_sub_agent", "stop_sub_agent"])
    result = await background_delegation_mod.render()
    assert "blocking by default" in result
    assert "get_sub_agent_progress" in result
    assert "Use message_sub_agent for new constraints or corrections." in result
    assert (
        "Cancel a task only if requested by the user, duplicate, obsolete, explicitly superseded, or clearly stalled: "
        "get_sub_agent_progress shows stale: true or idle_seconds well beyond the expected duration of current_step. "
        "Do not redispatch a task while an active child is already handling it." in result
    )
    assert "background work is the only outstanding work" in result
    assert "do not call sleep, schedule a heartbeat, or re-dispatch" in result
    assert "result is persisted and a completion follow-up wakes you automatically" in result
    assert "if the user returns before that follow-up appears" in result


async def test_messaging_and_cancel_sentences_require_their_tools(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))

    set_tools(["get_sub_agent_progress"])
    progress_only = await background_delegation_mod.render()
    assert "Before interrupting, use get_sub_agent_progress." in progress_only
    assert "message_sub_agent" not in progress_only
    assert "Cancel a task" not in progress_only

    set_tools(["get_sub_agent_progress", "message_sub_agent"])
    with_messaging = await background_delegation_mod.render()
    assert "Use message_sub_agent for new constraints or corrections." in with_messaging
    assert "Cancel a task" not in with_messaging

    set_tools(["get_sub_agent_progress", "stop_sub_agent"])
    with_cancel = await background_delegation_mod.render()
    assert "message_sub_agent" not in with_cancel
    assert (
        "Cancel a task only if requested by the user, duplicate, obsolete, explicitly superseded, or clearly stalled"
        in with_cancel
    )


async def test_present_when_tools_unbound(monkeypatch):
    """An unbound catalog (``available_tool_names is None``) renders the block —
    mirrors the available_wiki render-when-unbound contract for preview/preload."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    result = await background_delegation_mod.render()
    assert "blocking by default" in result


async def test_skips_cache_when_delegation_tool_not_bound(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    set_tools([])

    with pytest.raises(SkipPromptBlockCache):
        await background_delegation_mod.render()


async def test_scope_key_agrees_with_render_guard(monkeypatch):
    """The cache key and the render guard read the same contextvar, so an
    enabled key must always pair with a render and a disabled key with a skip."""
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    reg = prompt_block_registry.get_block("background_delegation")
    assert reg is not None
    assert reg.scope_key is not None

    set_tools([])
    assert (
        reg.scope_key() == "get_sub_agent_progress:unavailable|message_sub_agent:unavailable|stop_sub_agent:unavailable"
    )
    with pytest.raises(SkipPromptBlockCache):
        await background_delegation_mod.render()

    set_tools(["get_sub_agent_progress"])
    assert (
        reg.scope_key() == "get_sub_agent_progress:available|message_sub_agent:unavailable|stop_sub_agent:unavailable"
    )
    assert "blocking by default" in await background_delegation_mod.render()

    set_tools(["get_sub_agent_progress", "message_sub_agent", "stop_sub_agent"])
    assert reg.scope_key() == "get_sub_agent_progress:available|message_sub_agent:available|stop_sub_agent:available"
    assert "blocking by default" in await background_delegation_mod.render()


async def test_warm_enabled_cache_does_not_leak_when_tool_is_disabled(monkeypatch):
    from framework.prompts.block_registry import PromptBlockRegistry

    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch)
    registration = prompt_block_registry.get_block("background_delegation")
    assert registration is not None
    registry = PromptBlockRegistry()
    registry._register(registration)

    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    with patch.object(
        registry,
        "_distributed_cache_keys",
        new=AsyncMock(side_effect=lambda cache_keys: cache_keys),
    ):
        set_tools(None)
        preloaded = await registry.build_blocks("MainAgent", names=["background_delegation"])
        set_tools(["get_sub_agent_progress", "message_sub_agent", "stop_sub_agent"])
        enabled = await registry.build_blocks("MainAgent", names=["background_delegation"])
        set_tools([])
        disabled = await registry.build_blocks("MainAgent", names=["background_delegation"])

    assert preloaded == enabled
    assert "background_delegation" in enabled
    assert disabled == {}
    # Cache isolation: the unbound preload and the all-enabled request share the
    # all-enabled-scoped entry; the disabled request computes a distinct key and
    # writes nothing (SkipPromptBlockCache), so no disabled-scoped entry exists.
    cached_scope_keys = [key.scope_key for key in registry._cache]
    assert cached_scope_keys == [
        "get_sub_agent_progress:available|message_sub_agent:available|stop_sub_agent:available"
    ]


async def test_omitted_when_background_tool_is_not_assigned_to_agent(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_TOKEN", "internal-token")
    _assign_background_tool(monkeypatch, assigned=False)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))

    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render()

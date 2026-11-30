import sys
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_tools
import framework.prompts  # noqa: F401 — trigger content discovery  # pyright: ignore[reportUnusedImport]
from framework.prompts.block_registry import (
    PromptBlockEmpty,
    prompt_block_registry,
)
from tests.fixtures.internal_proxy import configure_test_internal_proxy
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

background_delegation_mod = sys.modules["_prompts.background_delegation"]

pytestmark = [pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _clean_context():  # pyright: ignore[reportUnusedFunction]
    clear_context()
    yield
    clear_context()


async def test_omitted_when_no_tenant_or_user(monkeypatch):
    configure_test_internal_proxy(monkeypatch)
    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render()


async def test_omitted_when_internal_proxy_unavailable(monkeypatch):
    configure_test_internal_proxy(monkeypatch, available=False)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render()


async def test_present_when_tenant_user_proxy_and_tool_bound(monkeypatch):
    configure_test_internal_proxy(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    set_tools(["get_agent_progress", "message_agent", "stop_agent"])
    result = await background_delegation_mod.render()
    assert "blocking by default" in result
    assert "get_agent_progress" in result
    assert "message_agent(recipient={'type': 'task', 'task_id': ...}, message=...)" in result
    assert (
        "Cancel a task only if requested by the user, duplicate, obsolete, explicitly superseded, or clearly stalled: "
        "get_agent_progress shows stale: true or idle_seconds well beyond the expected duration of current_step. "
        "Do not redispatch a task while an active child is already handling it." in result
    )
    assert "background work is the only outstanding work" in result
    assert "do not call sleep, schedule a heartbeat, or re-dispatch" in result
    assert "result is persisted and a completion follow-up wakes you automatically" in result
    assert "if the user returns before that follow-up appears" in result


async def test_messaging_and_cancel_sentences_require_their_tools(monkeypatch):
    configure_test_internal_proxy(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))

    set_tools(["get_agent_progress"])
    progress_only = await background_delegation_mod.render()
    assert "Before interrupting, use get_agent_progress." in progress_only
    assert "message_agent" not in progress_only
    assert "Cancel a task" not in progress_only

    set_tools(["get_agent_progress", "message_agent"])
    with_messaging = await background_delegation_mod.render()
    assert "message_agent(recipient={'type': 'task', 'task_id': ...}, message=...)" in with_messaging
    assert "Cancel a task" not in with_messaging

    set_tools(["get_agent_progress", "stop_agent"])
    with_cancel = await background_delegation_mod.render()
    assert "message_agent" not in with_cancel
    assert (
        "Cancel a task only if requested by the user, duplicate, obsolete, explicitly superseded, or clearly stalled"
        in with_cancel
    )


async def test_skips_cache_when_delegation_tool_not_bound(monkeypatch):
    configure_test_internal_proxy(monkeypatch)
    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    set_tools([])

    with pytest.raises(PromptBlockEmpty):
        await background_delegation_mod.render()


async def test_warm_enabled_cache_does_not_leak_when_tool_is_disabled(monkeypatch):
    from framework.database.connection import tenant_context
    from framework.prompts.block_registry import PromptBlockRegistry

    configure_test_internal_proxy(monkeypatch)
    registration = prompt_block_registry.get_block("background_delegation")
    assert registration is not None
    registry = PromptBlockRegistry()
    registry._register(registration)

    set_full_context_fixture(bearer_token=None, tenant_id="t", user_id=canonical_test_user_id("u1"))
    async with tenant_context("t"):
        with patch.object(
            registry,
            "_distributed_cache_keys",
            new=AsyncMock(side_effect=lambda cache_keys: cache_keys),
        ):
            set_tools(None)
            preloaded = await registry.build_blocks("MainAgent", names=["background_delegation"])
            set_tools(["get_agent_progress", "message_agent", "stop_agent"])
            enabled = await registry.build_blocks("MainAgent", names=["background_delegation"])
            configure_test_internal_proxy(monkeypatch, available=False)
            unavailable = await registry.build_blocks("MainAgent", names=["background_delegation"])
            configure_test_internal_proxy(monkeypatch)
            restored = await registry.build_blocks("MainAgent", names=["background_delegation"])
            set_tools([])
            disabled = await registry.build_blocks("MainAgent", names=["background_delegation"])

    assert preloaded == {}
    assert "background_delegation" in enabled
    assert disabled == {}
    assert unavailable == {}
    assert restored == enabled

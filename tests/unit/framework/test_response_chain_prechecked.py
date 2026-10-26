"""Unit tests for ResponseChainManager.load() with prechecked=True.

These guard the optimisation that lets the endpoint layer skip the
``ConversationService.get_last_response_id`` round-trip after it has
already loaded the conversation row for checkpoint windowing.
"""

from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.response_chain import ResponseChainManager
from framework.models.executable import ExecutionContext

pytestmark = pytest.mark.unit


def _make_context(conversation_id: str = "conv_1") -> ExecutionContext:
    return ExecutionContext(
        call_id="call_1",
        parent_call_id=None,
        root_call_id="call_1",
        conversation_id=conversation_id,
    )


@pytest.mark.asyncio
async def test_load_prechecked_skips_db_lookup_when_metrics_absent():
    """With prechecked=True and no seeded metrics, no DB call should fire."""
    ctx = _make_context()
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.get_last_response_id",
        new=AsyncMock(return_value=None),
    ) as mocked:
        await manager.load(history_has_interrupted_turn=False, prechecked=True)

    mocked.assert_not_called()
    assert "last_response_id" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_load_prechecked_skips_db_lookup_when_metrics_seeded():
    """With prechecked=True and seeded metrics, manager trusts the seed."""
    ctx = _make_context()
    ctx.add_custom_metric("last_response_id", "resp_abc")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.get_last_response_id",
        new=AsyncMock(return_value="resp_SHOULD_NOT_BE_USED"),
    ) as mocked:
        await manager.load(history_has_interrupted_turn=False, prechecked=True)

    mocked.assert_not_called()
    assert ctx.custom_metrics["last_response_id"] == "resp_abc"
    assert ctx.custom_metrics["last_response_provider"] == "openai"


@pytest.mark.asyncio
async def test_load_prechecked_with_interrupted_turn_clears_seed():
    """prechecked + interrupted turn still clears the seeded metrics."""
    ctx = _make_context()
    ctx.add_custom_metric("last_response_id", "resp_abc")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with (
        patch(
            "framework.services.conversation_service.ConversationService.get_last_response_id",
            new=AsyncMock(return_value=None),
        ) as mock_get,
        patch(
            "framework.services.conversation_service.ConversationService.clear_last_response_id",
            new=AsyncMock(),
        ) as mock_clear,
    ):
        await manager.load(history_has_interrupted_turn=True, prechecked=True)

    mock_get.assert_not_called()
    mock_clear.assert_awaited_once_with("conv_1")
    assert "last_response_id" not in ctx.custom_metrics
    assert "last_response_provider" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_load_prechecked_drops_seed_when_effective_model_changes():
    """A provider match is insufficient when the effective model changed.

    The seeded id is dropped from the turn's metrics, and no clearing UPDATE is
    spent on the critical path: an id for another model is unusable by every
    read path, and ``record()`` overwrites the persisted row at end of turn.
    """
    ctx = _make_context()
    ctx.add_custom_metric("last_response_id", "resp_prior_model")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.5")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(),
    ) as mock_clear:
        await manager.load(history_has_interrupted_turn=False, prechecked=True)

    mock_clear.assert_not_awaited()
    assert manager.prepare_metadata() == {}
    assert "last_response_model" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_load_without_prechecked_still_queries_db():
    """Without prechecked, fallback DB lookup fires when metrics are missing."""
    ctx = _make_context()
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.get_last_response_id",
        new=AsyncMock(return_value="resp_persisted"),
    ) as mocked:
        await manager.load(history_has_interrupted_turn=False)

    mocked.assert_awaited_once_with("conv_1", provider="openai", model="openai/gpt-5.4")
    assert ctx.custom_metrics["last_response_id"] == "resp_persisted"
    assert ctx.custom_metrics["last_response_provider"] == "openai"


@pytest.mark.asyncio
async def test_load_without_prechecked_drops_the_same_incompatible_seed():
    """Both routes to "no usable id" end in the same state.

    How the manager learns the seeded id does not match — the endpoint's
    precheck or its own DB lookup — cannot change what it then does with it.
    """
    ctx = _make_context()
    ctx.add_custom_metric("last_response_id", "resp_prior_model")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.5")

    with (
        patch(
            "framework.services.conversation_service.ConversationService.get_last_response_id",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "framework.services.conversation_service.ConversationService.clear_last_response_id",
            new=AsyncMock(),
        ) as mock_clear,
    ):
        await manager.load(history_has_interrupted_turn=False)

    mock_clear.assert_not_awaited()
    assert manager.prepare_metadata() == {}
    assert "last_response_model" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_load_prechecked_noop_for_non_chainable_provider():
    """Anthropic (non-chainable provider) short-circuits before the prechecked branch."""
    ctx = _make_context()
    manager = ResponseChainManager(context=ctx, provider=None, model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.get_last_response_id",
        new=AsyncMock(return_value="resp_ignored"),
    ) as mocked:
        await manager.load(history_has_interrupted_turn=False, prechecked=True)

    mocked.assert_not_called()
    assert "last_response_id" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_load_prechecked_noop_for_sub_agent():
    """Sub-agent scope short-circuits before any chaining logic."""
    ctx = ExecutionContext(
        call_id="sub_1",
        parent_call_id="root_1",
        root_call_id="root_1",
        conversation_id="conv_1",
    )
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.get_last_response_id",
        new=AsyncMock(return_value="resp_ignored"),
    ) as mocked:
        await manager.load(history_has_interrupted_turn=False, prechecked=True)

    mocked.assert_not_called()


@pytest.mark.asyncio
async def test_scoped_sub_agent_load_uses_scoped_lookup_even_when_prechecked():
    ctx = ExecutionContext(
        call_id="sub_1",
        parent_call_id="root_1",
        root_call_id="root_1",
        conversation_id="conv_1",
    )
    ctx.add_custom_metric("last_response_id", "resp_root")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4", scope_key="scope_1")

    with (
        patch(
            "framework.services.conversation_service.ConversationService.get_last_response_id",
            new=AsyncMock(return_value="resp_root"),
        ) as mock_root,
        patch(
            "framework.services.conversation_service.ConversationService.get_scoped_last_response_id",
            new=AsyncMock(return_value="resp_scoped"),
        ) as mock_scoped,
    ):
        await manager.load(history_has_interrupted_turn=False, prechecked=True)

    mock_root.assert_not_called()
    mock_scoped.assert_awaited_once_with("conv_1", "scope_1", provider="openai", model="openai/gpt-5.4")
    assert ctx.custom_metrics["last_response_id"] == "resp_root"
    assert ctx.custom_metrics["last_response_provider"] == "openai"
    assert manager.prepare_metadata() == {"previous_response_id": "resp_scoped"}


@pytest.mark.asyncio
async def test_scoped_sub_agent_record_persists_scoped_response_id():
    ctx = ExecutionContext(
        call_id="sub_1",
        parent_call_id="root_1",
        root_call_id="root_1",
        conversation_id="conv_1",
    )
    ctx.add_custom_metric("last_response_id", "resp_root")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4", scope_key="scope_1")

    with patch(
        "framework.services.conversation_service.ConversationService.set_scoped_last_response_id",
        new=AsyncMock(),
    ) as mock_set:
        await manager.record({"response_id": "resp_new"})

    mock_set.assert_awaited_once_with("conv_1", "scope_1", "resp_new", "openai", "openai/gpt-5.4")
    assert ctx.custom_metrics["last_response_id"] == "resp_root"
    assert ctx.custom_metrics["last_response_provider"] == "openai"
    assert manager.prepare_metadata() == {"previous_response_id": "resp_new"}

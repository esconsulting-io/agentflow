"""Unit tests for ``framework.agents.response_chain`` covering
``_resolve_provider``, ``prepare_metadata``, ``record``, and
``handle_stale_id_error``.

``load`` has its own dedicated test file (``test_response_chain_prechecked``);
this module fills in the surrounding surface so the response-id lifecycle
is covered end-to-end.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents.response_chain import ResponseChainManager, _resolve_provider
from framework.models.executable import ExecutionContext

pytestmark = pytest.mark.unit


def _make_root_context(conversation_id: str = "conv_1") -> ExecutionContext:
    return ExecutionContext(
        call_id="call_1",
        parent_call_id=None,
        root_call_id="call_1",
        conversation_id=conversation_id,
    )


def _make_sub_agent_context(conversation_id: str = "conv_1") -> ExecutionContext:
    return ExecutionContext(
        call_id="sub_1",
        parent_call_id="root_1",
        root_call_id="root_1",
        conversation_id=conversation_id,
    )


# ---------------------------------------------------------------------------
# _resolve_provider
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("openai/gpt-5.1-mini", "openai"),
        ("xai/grok-2", "xai"),
        # Non-chainable providers return None so callers skip response_id
        # bookkeeping entirely for those models.
        ("anthropic/claude-3-5-sonnet-20241022", None),
        ("bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0", None),
        # Bare ``gpt-*`` names resolve to "openai" via the default inference
        # in ``extract_provider`` — response chaining works for those too.
        ("gpt-5.1-mini", "openai"),
    ],
)
def test_resolve_provider_known_models(model, expected):
    assert _resolve_provider(model) == expected


def test_resolve_provider_returns_none_for_non_strings():
    assert _resolve_provider(None) is None
    assert _resolve_provider(123) is None  # type: ignore[arg-type]
    assert _resolve_provider([]) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# prepare_metadata
# ---------------------------------------------------------------------------


def test_prepare_metadata_empty_when_provider_is_none():
    ctx = _make_root_context()
    # No chainable provider — metadata must be empty regardless of seeded state.
    ctx.add_custom_metric("last_response_id", "resp_abc")
    ctx.add_custom_metric("last_response_provider", "openai")

    manager = ResponseChainManager(context=ctx, provider=None, model="openai/gpt-5.4")
    assert manager.prepare_metadata() == {}


def test_prepare_metadata_sets_previous_response_id_on_match():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_abc")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")

    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")
    assert manager.prepare_metadata() == {"previous_response_id": "resp_abc"}


def test_prepare_metadata_skips_previous_response_id_for_different_model():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_abc")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")

    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.5")
    assert manager.prepare_metadata() == {}


def test_prepare_metadata_skips_legacy_state_without_model():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_abc")
    ctx.add_custom_metric("last_response_provider", "openai")

    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")
    assert manager.prepare_metadata() == {}


def test_prepare_metadata_rejects_malformed_response_id():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_abc  ")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")

    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")
    with pytest.raises(ValueError, match="last_response_id cannot include leading or trailing whitespace"):
        manager.prepare_metadata()


def test_prepare_metadata_skips_when_provider_mismatched():
    # We're on OpenAI today but the stored ID was recorded against xAI —
    # must not leak it across providers.
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_abc")
    ctx.add_custom_metric("last_response_provider", "xai")

    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")
    assert manager.prepare_metadata() == {}


def test_prepare_metadata_skips_when_id_missing_or_blank():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "")
    ctx.add_custom_metric("last_response_provider", "openai")

    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")
    assert manager.prepare_metadata() == {}


# ---------------------------------------------------------------------------
# record
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_clears_stale_response_id_for_non_chainable_provider():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_stale")
    ctx.add_custom_metric("last_response_provider", "openai")
    manager = ResponseChainManager(context=ctx, provider=None, model="openai/gpt-5.4")

    with (
        patch(
            "framework.services.conversation_service.ConversationService.set_last_response_id",
            new=AsyncMock(),
        ) as mock_set,
        patch(
            "framework.services.conversation_service.ConversationService.clear_last_response_id",
            new=AsyncMock(),
        ) as mock_clear,
    ):
        await manager.invalidate_for_prompt_change()
        mock_clear.assert_not_awaited()
        await manager.record({"response_id": "resp_abc"})

    mock_set.assert_not_called()
    mock_clear.assert_awaited_once_with("conv_1")
    assert "last_response_id" not in ctx.custom_metrics
    assert "last_response_provider" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_record_clears_at_most_once_per_run_for_non_chainable_provider():
    """A non-chaining provider clears the persisted id once, then skips the
    redundant per-turn clearing UPDATE on subsequent turns of the same run."""
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_stale")
    ctx.add_custom_metric("last_response_provider", "openai")
    manager = ResponseChainManager(context=ctx, provider=None, model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(),
    ) as mock_clear:
        await manager.record({"response_id": "resp_abc"})
        await manager.record({"response_id": "resp_def"})
        await manager.record({})

    mock_clear.assert_awaited_once_with("conv_1")


@pytest.mark.asyncio
async def test_record_skips_clear_when_load_proved_no_persisted_id():
    """When the prechecked endpoint seam proved the row holds no id, the
    non-chaining record() issues zero clearing UPDATEs."""
    ctx = _make_root_context()
    manager = ResponseChainManager(context=ctx, provider=None, model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(),
    ) as mock_clear:
        # prechecked + root + no seeded id => persisted row is known-absent.
        await manager.load(history_has_interrupted_turn=False, prechecked=True)
        await manager.record({"response_id": "resp_abc"})
        await manager.record({})

    mock_clear.assert_not_called()
    assert "last_response_id" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_record_clears_once_after_provider_switch_to_non_chaining():
    """Switching chaining->non-chaining mid-conversation: the row still holds
    a persisted id (seeded by the endpoint), so the non-chaining run clears it
    exactly once and skips thereafter."""
    ctx = _make_root_context()
    # Endpoint preloaded a persisted id from the prior chaining turn.
    ctx.add_custom_metric("last_response_id", "resp_from_prior_openai_turn")
    ctx.add_custom_metric("last_response_provider", "openai")
    manager = ResponseChainManager(context=ctx, provider=None, model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(),
    ) as mock_clear:
        await manager.load(history_has_interrupted_turn=False, prechecked=True)
        await manager.record({"response_id": "resp_abc"})
        await manager.record({})

    mock_clear.assert_awaited_once_with("conv_1")


@pytest.mark.asyncio
async def test_record_persists_new_response_id_for_root_agent():
    ctx = _make_root_context()
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.set_last_response_id",
        new=AsyncMock(),
    ) as mock_set:
        await manager.record({"response_id": "resp_abc"})

    mock_set.assert_awaited_once_with("conv_1", "resp_abc", "openai", "openai/gpt-5.4")
    assert ctx.custom_metrics["last_response_id"] == "resp_abc"
    assert ctx.custom_metrics["last_response_provider"] == "openai"
    assert ctx.custom_metrics["last_response_model"] == "openai/gpt-5.4"


@pytest.mark.asyncio
async def test_record_rejects_malformed_response_id():
    ctx = _make_root_context()
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with pytest.raises(ValueError, match="response_id cannot include leading or trailing whitespace"):
        await manager.record({"response_id": "resp_abc "})


@pytest.mark.asyncio
async def test_record_sub_agent_updates_metrics_but_skips_db():
    """Sub-agent turns share the same response-id bookkeeping in-memory so
    the parent can reference their state, but must not touch the persisted
    conversation metadata — that row belongs to the root agent.
    """
    ctx = _make_sub_agent_context()
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.set_last_response_id",
        new=AsyncMock(),
    ) as mock_set:
        await manager.record({"response_id": "resp_sub"})

    mock_set.assert_not_called()
    assert ctx.custom_metrics["last_response_id"] == "resp_sub"


@pytest.mark.asyncio
async def test_record_clears_response_id_when_missing_in_payload():
    # A response with no response_id means we must clear any stale chain —
    # the next turn will start fresh.
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_stale")
    ctx.add_custom_metric("last_response_provider", "openai")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(),
    ) as mock_clear:
        await manager.record({})  # no response_id key

    mock_clear.assert_awaited_once_with("conv_1")
    assert "last_response_id" not in ctx.custom_metrics
    assert "last_response_provider" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_record_swallows_persist_errors_but_still_updates_metrics():
    """A transient DB error during persist must not fail the user's turn.
    In-memory state is updated regardless so the current response is used
    for the rest of the request.
    """
    ctx = _make_root_context()
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.set_last_response_id",
        new=AsyncMock(side_effect=ConnectionError("db down")),
    ):
        await manager.record({"response_id": "resp_abc"})

    # In-memory state reflects the new response even though persist failed.
    assert ctx.custom_metrics["last_response_id"] == "resp_abc"


@pytest.mark.asyncio
async def test_record_swallows_clear_errors():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_stale")
    ctx.add_custom_metric("last_response_provider", "openai")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(side_effect=OSError("network")),
    ):
        await manager.record({})

    # Metrics still cleared in-memory even though the DB clear errored.
    assert "last_response_id" not in ctx.custom_metrics


# ---------------------------------------------------------------------------
# handle_stale_id_error
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_handle_stale_id_error_clears_metrics_and_persists_for_root():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_stale")
    ctx.add_custom_metric("last_response_provider", "openai")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    err = SimpleNamespace(previous_response_id="resp_stale", model="openai/gpt-5.1-mini")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(),
    ) as mock_clear:
        await manager.handle_stale_id_error(err)

    mock_clear.assert_awaited_once_with("conv_1")
    assert "last_response_id" not in ctx.custom_metrics
    assert "last_response_provider" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_prompt_change_clears_native_continuation_before_next_model_call():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_old_prompt")
    ctx.add_custom_metric("last_response_provider", "openai")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(),
    ) as mock_clear:
        await manager.invalidate_for_prompt_change()

    mock_clear.assert_awaited_once_with("conv_1")
    assert manager.prepare_metadata() == {}
    assert ctx.custom_metrics["response_chain_fallback_reason"] == "prompt_changed"


@pytest.mark.asyncio
async def test_stale_id_clear_wins_over_inflight_record_persist():
    """A ``record()`` persist is scheduled fire-and-forget; ``handle_stale_id_error``
    clears directly. The clear must serialize behind the in-flight persist so a
    pending ``set(X)`` can't land AFTER the clear and re-seed a stale id — the
    last DB write must be the clear.
    """
    ctx = _make_root_context()
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    db_ops: list[str] = []

    async def _slow_set(conversation_id, response_id, provider, model):  # noqa: ARG001
        # Genuinely in-flight when the stale-id clear is issued.
        await asyncio.sleep(0.05)
        db_ops.append("set")

    async def _clear(conversation_id):  # noqa: ARG001
        db_ops.append("clear")

    err = SimpleNamespace(previous_response_id="resp_abc", model="openai/gpt-5.1-mini")

    with (
        patch(
            "framework.services.conversation_service.ConversationService.set_last_response_id",
            new=_slow_set,
        ),
        patch(
            "framework.services.conversation_service.ConversationService.clear_last_response_id",
            new=_clear,
        ),
    ):
        # record() schedules the persist (fire-and-forget) and returns while the
        # set is still sleeping.
        await manager.record({"response_id": "resp_abc"})
        # Stale-id recovery clears — must drain the pending set first.
        await manager.handle_stale_id_error(err)
        # Let any stray un-drained task finish so we observe true final order.
        await asyncio.sleep(0.1)

    assert db_ops == ["set", "clear"], f"clear must be the last write, got: {db_ops}"


@pytest.mark.asyncio
async def test_terminal_drain_waits_for_inflight_response_id_persist():
    manager = ResponseChainManager(
        context=_make_root_context(),
        provider="openai",
        model="openai/gpt-5.4",
    )
    persisted = asyncio.Event()

    async def _set(*_args):
        await asyncio.sleep(0.01)
        persisted.set()

    with patch(
        "framework.services.conversation_service.ConversationService.set_last_response_id",
        new=_set,
    ):
        await manager.record({"response_id": "resp_terminal"})
        await manager.drain_persistence()

    assert persisted.is_set()


@pytest.mark.asyncio
async def test_handle_stale_id_error_sub_agent_skips_db_clear():
    # Sub-agent scope must not clear the root conversation's persisted ID.
    ctx = _make_sub_agent_context()
    ctx.add_custom_metric("last_response_id", "resp_stale")
    ctx.add_custom_metric("last_response_provider", "openai")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    err = SimpleNamespace(previous_response_id="resp_stale", model="openai/gpt-5.1-mini")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(),
    ) as mock_clear:
        await manager.handle_stale_id_error(err)

    mock_clear.assert_not_called()
    # In-memory metrics still cleared so the retry with full history works.
    assert "last_response_id" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_handle_stale_id_error_swallows_db_errors():
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_stale")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    err = SimpleNamespace(previous_response_id="resp_stale", model="openai/gpt-5.1-mini")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(side_effect=RuntimeError("db down")),
    ):
        # Must not raise — a retry after stale-id detection shouldn't be
        # blocked by a secondary DB failure.
        await manager.handle_stale_id_error(err)

    assert "last_response_id" not in ctx.custom_metrics


# ---------------------------------------------------------------------------
# load — exception paths (prechecked branch already covered elsewhere)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_swallows_db_errors_during_lookup():
    """When the DB read fails, load() must not raise — the request continues
    without a chained response_id rather than breaking the user's turn.
    """
    ctx = _make_root_context()
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.get_last_response_id",
        new=AsyncMock(side_effect=ConnectionError("db down")),
    ):
        await manager.load(history_has_interrupted_turn=False)

    assert "last_response_id" not in ctx.custom_metrics


@pytest.mark.asyncio
async def test_load_swallows_db_errors_during_interrupted_turn_clear():
    """If clearing a chained ID after an interrupted turn fails at the DB
    layer, the in-memory state is still cleared so the retry path is clean.
    """
    ctx = _make_root_context()
    ctx.add_custom_metric("last_response_id", "resp_stale")
    ctx.add_custom_metric("last_response_provider", "openai")
    ctx.add_custom_metric("last_response_model", "openai/gpt-5.4")
    manager = ResponseChainManager(context=ctx, provider="openai", model="openai/gpt-5.4")

    with patch(
        "framework.services.conversation_service.ConversationService.clear_last_response_id",
        new=AsyncMock(side_effect=OSError("network")),
    ):
        await manager.load(history_has_interrupted_turn=True, prechecked=True)

    assert "last_response_id" not in ctx.custom_metrics
    assert "last_response_provider" not in ctx.custom_metrics

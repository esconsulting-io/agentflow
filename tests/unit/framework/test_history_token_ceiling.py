"""Tests for ``fit_recent_tail_to_budget`` and ``HistoryBudgetExceeded``.

The token-budget ceiling kicks in inside ``_manage_history_core`` AFTER
``_calculate_recent_count`` produces the count-based recent slice. It
recursively drops the OLDEST messages in the tail until the slice fits
the per-call token budget, with tool-boundary protection.

Real LiteLLM token-counting is slow under unit-test conditions, so these
tests stub ``_count_message_tokens`` with a deterministic byte counter.
The real counter is exercised by integration profiles.
"""

import types

import pytest

import framework.agents.conversation_memory as conv_memory
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    MemoryConfig,
    fit_recent_tail_to_budget,
)
from framework.services.conversation_service import ConversationService

pytestmark = pytest.mark.unit


def _byte_token_count(messages: list[dict], model: str) -> int:  # noqa: ARG001
    """Deterministic ~tokens-per-message stand-in: count chars in content."""
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        for tc in msg.get("tool_calls") or []:
            args = tc.get("function", {}).get("arguments")
            if isinstance(args, str):
                total += len(args)
    return total


@pytest.fixture(autouse=True)
def _stub_token_counter(monkeypatch):
    """Replace the LiteLLM token counter with a fast deterministic stand-in."""
    monkeypatch.setattr(conv_memory, "_count_message_tokens", _byte_token_count)


# ---------------------------------------------------------------------------
# Fake LLM service for ``_manage_history_core`` summarization paths
# ---------------------------------------------------------------------------


class _FakeLLMService:
    def __init__(self):
        self.prompts: list[str] = []

    async def create_chat_completion(
        self,
        *,
        messages,
        model,  # noqa: ARG002
        temperature,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning_effort=None,  # noqa: ARG002
        model_use_case=None,  # noqa: ARG002
    ):
        self.prompts.append(messages[0]["content"])
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=f"summary-{len(self.prompts)}"))]
        )


def _seq_map(history: list[dict]) -> list[int | None]:
    seq_map: list[int | None] = []
    counter = 0
    for msg in history:
        if msg.get("role") == "system":
            seq_map.append(None)
        else:
            counter += 1
            seq_map.append(counter)
    return seq_map


def _install_checkpoint_store(monkeypatch) -> dict[str, dict]:
    store: dict[str, dict] = {}

    async def _get(conversation_id: str):
        return store.get(conversation_id)

    async def _cas(conversation_id: str, checkpoint: dict, expected_updated_at: str | None):
        current = store.get(conversation_id)
        current_updated_at = current.get("updated_at") if isinstance(current, dict) else None
        if expected_updated_at is not None and current_updated_at != expected_updated_at:
            return False
        store[conversation_id] = checkpoint
        return True

    monkeypatch.setattr(ConversationService, "get_memory_checkpoint", staticmethod(_get))
    monkeypatch.setattr(ConversationService, "compare_and_set_memory_checkpoint", staticmethod(_cas))
    return store


def _stub_system_events(monkeypatch) -> None:
    async def _add(**_kwargs):
        return None

    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add))


# ---------------------------------------------------------------------------
# fit_recent_tail_to_budget — direct unit tests
# ---------------------------------------------------------------------------


def test_fit_recent_tail_no_max_tokens_passthrough():
    """``max_tokens=None`` (model has no registered context window) → passthrough."""
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    result = fit_recent_tail_to_budget(msgs, max_tokens=None, model="unknown-model")
    assert result == msgs


def test_fit_recent_tail_under_budget_passthrough():
    """Tail under budget → unchanged."""
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    result = fit_recent_tail_to_budget(msgs, max_tokens=10_000, model="openai/gpt-5.4")
    assert len(result) == 2


def test_fit_recent_tail_recursively_shrinks_until_under_budget():
    """Tail over budget → drop oldest until it fits."""
    big = "x" * 100
    msgs = [
        {"role": "user", "content": big},
        {"role": "assistant", "content": big},
        {"role": "user", "content": big},
        {"role": "assistant", "content": "small"},
    ]
    # Budget tighter than 4 big messages — recursive shrink.
    result = fit_recent_tail_to_budget(msgs, max_tokens=200, model="openai/gpt-5.4")
    assert len(result) < len(msgs)
    # Most recent message preserved.
    assert result[-1]["content"] == "small"


def test_fit_recent_tail_tool_boundary_protection_drops_orphaned_tool():
    """If shrinking exposes a tool-message head, also drop it."""
    big = "x" * 100
    msgs = [
        {"role": "user", "content": big},
        {
            "role": "assistant",
            "content": big,
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "t1", "content": big},
        {"role": "assistant", "content": "small"},
    ]
    result = fit_recent_tail_to_budget(msgs, max_tokens=200, model="openai/gpt-5.4")
    # Resulting head is never a tool message — would be invalid for the LLM.
    if result:
        assert result[0]["role"] != "tool"


def test_fit_recent_tail_single_message_over_budget_returns_single_msg():
    """Single message larger than budget → returns single-message list.

    Caller (``_manage_history_core`` / ``reactive_recovery``) detects this
    and raises ``HistoryBudgetExceeded``.
    """
    huge = "x" * 1_000
    msgs = [{"role": "user", "content": huge}]
    result = fit_recent_tail_to_budget(msgs, max_tokens=100, model="openai/gpt-5.4")
    assert len(result) == 1
    assert result[0]["content"] == huge


def test_fit_recent_tail_empty_input():
    assert fit_recent_tail_to_budget([], max_tokens=100, model="openai/gpt-5.4") == []


# ---------------------------------------------------------------------------
# _manage_history_core integration — raises HistoryBudgetExceeded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_manage_core_raises_history_budget_exceeded_when_single_msg_too_big(monkeypatch):
    """When the recent tail collapses to a single oversized message, raise."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            max_conversation_messages=4,
            keep_messages=2,
            recent_tail_pct=0.000001,  # absurdly tight per-call budget
        ),
        llm_service=llm,
    )

    huge = "x" * 5_000
    history = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": huge},
    ]

    with pytest.raises(HistoryBudgetExceeded) as excinfo:
        await manager.manage_conversation_history(
            history,
            conversation_id="conv_budget_exceeded",
            seq_map=_seq_map(history),
            active_model="openai/gpt-5.4",
        )

    assert excinfo.value.budget_tokens >= 0
    assert excinfo.value.message_tokens > excinfo.value.budget_tokens
    assert "smaller query" in str(excinfo.value).lower() or "row limit" in str(excinfo.value).lower()


@pytest.mark.asyncio
async def test_manage_core_no_active_model_skips_token_ceiling(monkeypatch):
    """Without ``active_model``, only count-based budget applies — no ceiling enforcement."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            max_conversation_messages=4,
            keep_messages=2,
            recent_tail_pct=0.001,
        ),
        llm_service=llm,
    )

    huge = "x" * 5_000
    history = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": huge},
    ]

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_no_active_model",
        seq_map=_seq_map(history),
    )
    assert pruned[0]["content"] == "system prompt"
    assert any(m.get("content") == huge for m in pruned)


@pytest.mark.asyncio
async def test_manage_core_uses_fitted_when_same_length_but_different_list(monkeypatch):
    """If ``fit_recent_tail_to_budget`` returns a same-length-but-different list,
    ``recent_msgs`` must be reassigned to the fitted result.

    Guards the identity-only check against a future refactor of
    ``fit_recent_tail_to_budget`` that returns a copy of the same length
    (e.g., dropping and re-adding a tool boundary message). Without the
    reassignment the over-budget tail would be passed to the LLM.
    """
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(
            max_conversation_messages=4,
            keep_messages=2,
            recent_tail_pct=0.5,
        ),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "system prompt"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "original-recent-1"},
        {"role": "assistant", "content": "original-recent-2"},
    ]

    sentinel = [
        {"role": "user", "content": "fitted-recent-1"},
        {"role": "assistant", "content": "fitted-recent-2"},
    ]

    def _fake_fit(messages, *, max_tokens, model):  # noqa: ARG001
        # Return a different list of the same length (no messages dropped).
        assert len(messages) == len(sentinel)
        return sentinel

    monkeypatch.setattr(conv_memory, "fit_recent_tail_to_budget", _fake_fit)

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_same_length_swap",
        seq_map=_seq_map(history),
        active_model="openai/gpt-5.4",
    )

    contents = [m.get("content") for m in pruned]
    assert "fitted-recent-1" in contents
    assert "fitted-recent-2" in contents
    assert "original-recent-1" not in contents
    assert "original-recent-2" not in contents

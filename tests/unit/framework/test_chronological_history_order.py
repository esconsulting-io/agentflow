"""Tests for the chronological-order fix in ``_manage_history_core``.

The first system message (the agent's role/instructions) anchors at index
0. All other messages — including additional system-role messages like
refinements injected mid-conversation by the reflection loop — stay in
their original chronological position alongside the rest of the body.
The summary replaces the OLDEST conversation messages, not interleaved
clusters.
"""

import types
from unittest.mock import AsyncMock

import pytest

from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig
from framework.agents.message_seq import SEQ_KEY
from framework.services.conversation_service import ConversationService

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _summary_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """History summaries resolve their model through the tenant waterfall; these tests pin its result."""
    monkeypatch.setattr(
        ConversationMemoryManager,
        "_resolve_summary_model",
        staticmethod(AsyncMock(return_value="openai/gpt-5.4")),
    )


class _FakeLLMService:
    def __init__(self):
        self.prompts: list[str] = []

    async def create_chat_completion(
        self,
        *,
        messages,
        model,  # noqa: ARG002
        stream,  # noqa: ARG002
        max_tokens,  # noqa: ARG002
        reasoning=None,  # noqa: ARG002
        context=None,  # noqa: ARG002
    ):
        self.prompts.append(messages[0]["content"])
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=f"summary-{len(self.prompts)}"))]
        )


def _stamp_seqs(history: list[dict]) -> list[dict]:
    """Stamp synthetic ``_seq`` on dicts; real system prompts get no seq."""
    counter = 0
    for msg in history:
        role = msg.get("role")
        if role == "system" and not (isinstance(msg.get("content"), str) and "<system_events>" in msg["content"]):
            msg.pop(SEQ_KEY, None)
        else:
            counter += 1
            msg[SEQ_KEY] = counter
    return history


def _is_summary_message(message: dict) -> bool:
    role = getattr(message.get("role"), "value", message.get("role"))
    content = message.get("content", "")
    return role == "user" and "<conversation_summary>" in content


def _install_checkpoint_store(monkeypatch) -> dict:
    store: dict[str, dict] = {}

    async def _get(conversation_id):
        return store.get(conversation_id)

    async def _cas(conversation_id, checkpoint, expected_updated_at):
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


@pytest.mark.asyncio
async def test_first_system_anchored_refinement_stays_chronological(monkeypatch):
    """Refinement system message in the recent tail keeps its position."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=4),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "primary role"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "u4"},
        {"role": "assistant", "content": "a4"},
        # Refinement injected mid-conversation by the reflection loop.
        {"role": "system", "content": "<refinement>retry</refinement>"},
        {"role": "user", "content": "u5"},
        {"role": "assistant", "content": "a5"},
    ]

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_chronological_recent",
        summarize_even_if_under_limit=True,
    )

    # First system anchored at index 0.
    assert pruned[0]["content"] == "primary role"
    # Summary message immediately after.
    assert _is_summary_message(pruned[1])
    # The refinement stays in chronological position inside the recent tail —
    # NOT lifted to the front block.
    pruned_contents = [m.get("content", "") for m in pruned]
    refinement_idx = pruned_contents.index("<refinement>retry</refinement>")
    assert refinement_idx > 1


@pytest.mark.asyncio
async def test_first_system_anchored_other_system_msgs_summarized_when_in_old_prefix(monkeypatch):
    """When a refinement falls in the summarized prefix, it's absorbed by the summary.

    The chronological flow stays coherent: the refinement was in position N
    when the LLM acted on it; if compaction drops everything before
    position N+keep_messages, that's the boundary and the refinement is
    inside what got summarized.
    """
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=4),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "primary role"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "system", "content": "<refinement>old retry</refinement>"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
        {"role": "user", "content": "u4"},
        {"role": "assistant", "content": "a4"},
        {"role": "user", "content": "u5"},
        {"role": "assistant", "content": "a5"},
    ]

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_chronological_summarized",
        summarize_even_if_under_limit=True,
    )

    # Anchored system prompt + summary + recent tail.
    assert pruned[0]["content"] == "primary role"
    assert _is_summary_message(pruned[1])
    # The old refinement is absorbed by the summary — NOT in the resulting
    # message list at all (its content went into the summarization prompt
    # instead).
    pruned_contents = [m.get("content", "") for m in pruned]
    assert "<refinement>old retry</refinement>" not in pruned_contents
    # But the summarization prompt did receive the refinement content.
    assert llm.prompts, "summarizer should have run"
    assert "old retry" in llm.prompts[0] or "<refinement>" in llm.prompts[0]


@pytest.mark.asyncio
async def test_first_system_message_role_preserved_at_index_zero(monkeypatch):
    """The first system message is the agent's role and stays at index 0."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=llm,
    )

    history = [{"role": "system", "content": "primary role"}]
    for i in range(20):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_first_system_anchored",
    )

    role = getattr(pruned[0].get("role"), "value", pruned[0].get("role"))
    assert role == "system"
    assert pruned[0]["content"] == "primary role"


@pytest.mark.asyncio
async def test_no_first_system_message_history_compacts_without_anchor(monkeypatch):
    """History without a leading system message still compacts cleanly."""
    _install_checkpoint_store(monkeypatch)
    _stub_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=llm,
    )

    history = []
    for i in range(15):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})

    pruned = await manager.manage_conversation_history(
        _stamp_seqs(history),
        conversation_id="conv_no_system_prompt",
        summarize_even_if_under_limit=True,
    )

    # No system anchor — leading slot is the summary.
    assert _is_summary_message(pruned[0])
    # Recent tail follows.
    assert len(pruned) >= 2

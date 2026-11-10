"""Tests for reactive ``ContextWindowExceededError`` recovery.

When LiteLLM raises ``ContextWindowExceededError`` at the create-response
boundary, the agent layer calls ``MemoryManager.reactive_recovery`` to
trim history aggressively (last ``HISTORY_KEEP_MESSAGES`` + summary at
the front), then retries the LLM call once. A second failure bubbles out
as a terminal error.

The visibility writer fires for the recovery path with
``trigger_reason="reactive_context_exceeded"``.
"""

import types
from unittest.mock import AsyncMock

import pytest

import framework.agents.conversation_memory as conv_memory
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    HistoryBudgetExceeded,
    MemoryConfig,
)
from framework.prompts.system_context import conversation_summary_event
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


def _byte_token_count(messages: list[dict], model: str) -> int:  # noqa: ARG001
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
    return total


@pytest.fixture(autouse=True)
def _stub_token_counter(monkeypatch):
    monkeypatch.setattr(conv_memory, "_count_message_tokens", _byte_token_count)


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


def _capture_system_events(monkeypatch) -> list[dict]:
    captured: list[dict] = []

    async def _add(**kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add))
    return captured


@pytest.mark.asyncio
async def test_reactive_recovery_keeps_last_keep_messages_with_summary_front(monkeypatch):
    captured = _capture_system_events(monkeypatch)
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=4, recent_tail_pct=0.5),
        llm_service=llm,
    )

    history = [{"role": "system", "content": "system"}]
    for i in range(20):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})

    recovered = await manager.reactive_recovery(
        history,
        model="openai/gpt-5.4",
        conversation_id="conv_recovery",
        parent_call_id=None,
        root_call_id="root",
    )

    # Anchored system + summary + tail (≤ keep_messages).
    assert recovered[0]["content"] == "system"
    assert "<conversation_summary>" in recovered[1]["content"]
    tail = recovered[2:]
    assert len(tail) <= 4
    # Most recent message preserved.
    assert tail[-1]["content"] == "a19"
    # Summary call ran once.
    assert len(llm.prompts) == 1
    # Visibility event written with reactive trigger.
    assert any((ev.get("extra_metadata") or {}).get("trigger_reason") == "reactive_context_exceeded" for ev in captured)


@pytest.mark.asyncio
async def test_reactive_recovery_no_history_returns_empty():
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=4),
        llm_service=llm,
    )
    result = await manager.reactive_recovery([], model="openai/gpt-5.4")
    assert result == []


@pytest.mark.asyncio
async def test_reactive_recovery_only_recent_no_summarization_needed(monkeypatch):
    """If history is short enough, no summary is built."""
    _capture_system_events(monkeypatch)
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=10),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
    ]

    recovered = await manager.reactive_recovery(
        history,
        model="openai/gpt-5.4",
        conversation_id="conv_short",
    )

    # Only the system anchor + the recent (which fits keep_messages).
    assert recovered[0]["content"] == "system"
    # No summary call needed.
    assert llm.prompts == []
    assert any(m.get("content") == "a1" for m in recovered)


@pytest.mark.asyncio
async def test_reactive_recovery_raises_history_budget_exceeded_on_oversize_single_msg(monkeypatch):
    """Single-message tail that still exceeds budget → terminal error."""
    _capture_system_events(monkeypatch)
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=1, recent_tail_pct=0.000001),
        llm_service=llm,
    )

    huge = "x" * 5_000
    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": huge},
    ]

    with pytest.raises(HistoryBudgetExceeded):
        await manager.reactive_recovery(
            history,
            model="openai/gpt-5.4",
            conversation_id="conv_oversize_single",
        )


@pytest.mark.asyncio
async def test_reactive_recovery_tool_boundary_protection(monkeypatch):
    """A leading 'tool' message in the recent slice gets dropped."""
    _capture_system_events(monkeypatch)
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=3),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "u1"},
        {
            "role": "assistant",
            "content": "a1",
            "tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "t1", "content": "result"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u2"},
    ]

    recovered = await manager.reactive_recovery(
        history,
        model="openai/gpt-5.4",
        conversation_id="conv_tool_boundary",
    )

    # The recent tail (last 3 = tool, assistant, user) had a leading tool
    # message; it was dropped to avoid orphaning the tool result.
    body = [
        m
        for m in recovered
        if m.get("role") not in ("system",) and "<conversation_summary>" not in m.get("content", "")
    ]
    if body:
        assert body[0]["role"] != "tool"


@pytest.mark.asyncio
async def test_reactive_recovery_summarization_failure_falls_back_to_recent_only(monkeypatch):
    """If the summary call fails, recovery returns front + recent without summary."""
    _capture_system_events(monkeypatch)

    class _FailingLLMService:
        async def create_chat_completion(self, **_kwargs):
            raise RuntimeError("simulated summary failure")

    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_FailingLLMService(),
    )

    history = [{"role": "system", "content": "system"}]
    for i in range(8):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})

    recovered = await manager.reactive_recovery(
        history,
        model="openai/gpt-5.4",
        conversation_id="conv_summary_fail",
    )

    # System anchored, no summary message inserted, recent tail follows.
    assert recovered[0]["content"] == "system"
    assert all("<conversation_summary>" not in m.get("content", "") for m in recovered)
    assert recovered[-1]["content"] == "a7"


@pytest.mark.asyncio
async def test_reactive_recovery_summarization_context_exceeded_falls_back_to_recent_only(monkeypatch):
    """If old_msgs itself overflows the summary call, fall through to the
    recent-tail path instead of escaping the recovery."""
    _capture_system_events(monkeypatch)

    from litellm.exceptions import ContextWindowExceededError

    class _CtxOverflowLLMService:
        async def create_chat_completion(self, **_kwargs):
            raise ContextWindowExceededError(
                message="too big",
                model="openai/gpt-5.4",
                llm_provider="openai",
            )

    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=2),
        llm_service=_CtxOverflowLLMService(),
    )

    history = [{"role": "system", "content": "system"}]
    for i in range(8):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})

    recovered = await manager.reactive_recovery(
        history,
        model="openai/gpt-5.4",
        conversation_id="conv_summary_ctx_overflow",
    )

    # Recovery returned without raising; the recent tail is intact and no
    # summary message was inserted.
    assert recovered[0]["content"] == "system"
    assert all("<conversation_summary>" not in m.get("content", "") for m in recovered)
    assert recovered[-1]["content"] == "a7"


@pytest.mark.asyncio
async def test_reactive_recovery_visibility_event_carries_reactive_trigger_reason(monkeypatch):
    """The system_event row from recovery carries trigger_reason='reactive_context_exceeded'."""
    captured = _capture_system_events(monkeypatch)
    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=4),
        llm_service=llm,
    )

    history = [{"role": "system", "content": "system"}]
    for i in range(20):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})

    await manager.reactive_recovery(
        history,
        model="openai/gpt-5.4",
        conversation_id="conv_visibility",
        parent_call_id="parent_xyz",
        root_call_id="root_abc",
    )

    visible = [ev for ev in captured if (ev.get("extra_metadata") or {}).get("show_in_timeline") is True]
    assert len(visible) >= 1
    ev = visible[0]
    metadata = ev["extra_metadata"]
    assert metadata["trigger_reason"] == "reactive_context_exceeded"
    assert metadata["compacted_count"] > 0
    assert ev["parent_call_id"] == "parent_xyz"
    assert ev["root_call_id"] == "root_abc"


@pytest.mark.asyncio
async def test_reactive_recovery_extracts_prior_summary_when_old_msgs_starts_with_summary(monkeypatch):
    """When the history fed to reactive_recovery already contains a leading
    ``<conversation_summary>`` event message (e.g. a prior proactive compaction
    landed and the next turn still overflowed the model window), the
    summarizer is called with that text as ``prior_summary`` and the summary
    message is stripped from the messages-to-summarize arg."""
    _capture_system_events(monkeypatch)

    captured: dict[str, object] = {}

    async def _fake_summarize(self, messages, *, model, prior_summary=None, usage_context=None, material_sink=None):  # noqa: ARG001
        captured["messages"] = list(messages)
        captured["prior_summary"] = prior_summary
        return "fresh recovery summary"

    monkeypatch.setattr(ConversationMemoryManager, "_summarize_messages", _fake_summarize)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(keep_messages=4, recent_tail_pct=0.5),
        llm_service=llm,
    )

    summary_msg = {"role": "user", "content": conversation_summary_event("prior summary text")}
    history = [{"role": "system", "content": "system"}, summary_msg]
    for i in range(20):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})

    await manager.reactive_recovery(
        history,
        model="openai/gpt-5.4",
        conversation_id="conv_recovery_with_prior_summary",
    )

    assert captured["prior_summary"] == "prior summary text"
    assert all(
        "<conversation_summary>" not in (m.get("content") or "")
        for m in captured["messages"]
        if isinstance(m.get("content"), str)
    )

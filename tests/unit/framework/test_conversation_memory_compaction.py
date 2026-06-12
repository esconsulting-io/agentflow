"""Stress tests for conversation-history compaction.

Covers the role-agnostic, message-count-driven compaction algorithm and the
durable visibility event that surfaces compaction in the timeline.
"""

from datetime import datetime, timezone
import types

import pytest

from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig
from framework.database.base import ConversationPartData
from framework.services.conversation_service import ConversationService
from framework.services.timeline_service import TimelineBuilder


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
        context=None,  # noqa: ARG002
    ):
        self.prompts.append(messages[0]["content"])
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=f"summary-{len(self.prompts)}"))]
        )


def _seq_map(history: list[dict]) -> list[int | None]:
    seq_map: list[int | None] = []
    counter = 0
    for msg in history:
        role = msg.get("role")
        if role == "system" and not (isinstance(msg.get("content"), str) and "<system_events>" in msg["content"]):
            seq_map.append(None)
        else:
            counter += 1
            seq_map.append(counter)
    return seq_map


def _is_summary_message(message: dict) -> bool:
    role = getattr(message.get("role"), "value", message.get("role"))
    content = message.get("content", "")
    return role == "user" and "<conversation_summary>" in content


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
    monkeypatch.setattr(
        ConversationService,
        "compare_and_set_memory_checkpoint",
        staticmethod(_cas),
    )
    return store


def _capture_system_events(monkeypatch) -> list[dict]:
    captured: list[dict] = []

    async def _add(**kwargs):
        captured.append(kwargs)
        return ConversationPartData(
            id=kwargs["part_id"],
            conversation_id=kwargs["conversation_id"],
            part_type="system_event",
            seq=0,
            content=kwargs["content"],
            extra_metadata=kwargs.get("extra_metadata"),
            parent_call_id=kwargs.get("parent_call_id"),
            root_call_id=kwargs.get("root_call_id"),
            started_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )

    monkeypatch.setattr(ConversationService, "add_system_event_part", staticmethod(_add))
    return captured


def _visibility_events(captured: list[dict]) -> list[dict]:
    return [ev for ev in captured if (ev.get("extra_metadata") or {}).get("show_in_timeline") is True]


def _sub_agent_history(num_assistant_pairs: int) -> list[dict]:
    """Sub-agent shape: 1 user turn + N alternating assistant/tool messages."""
    history: list[dict] = [
        {"role": "system", "content": "You are a sub-agent."},
        {"role": "user", "content": "Delegated query: investigate X"},
    ]
    for i in range(num_assistant_pairs):
        history.append({"role": "assistant", "content": f"working step {i}"})
        history.append({"role": "tool", "tool_call_id": f"tc_{i}", "content": f"tool result {i}"})
    return history


def _main_agent_history(num_user_turns: int, total_messages: int) -> list[dict]:
    """Main-agent shape: spread user turns evenly through total messages."""
    history: list[dict] = [{"role": "system", "content": "You are the main agent."}]
    body_count = total_messages
    user_positions = {round(i * body_count / num_user_turns) for i in range(num_user_turns)}
    user_idx = 0
    for i in range(body_count):
        if i in user_positions and user_idx < num_user_turns:
            history.append({"role": "user", "content": f"u{user_idx}"})
            user_idx += 1
        elif i % 2 == 0:
            history.append({"role": "assistant", "content": f"a{i}"})
        else:
            history.append({"role": "tool", "tool_call_id": f"tc_{i}", "content": f"t{i}"})
    return history


@pytest.mark.asyncio
async def test_sub_agent_history_with_one_user_turn_compacts(monkeypatch):
    """1 user turn + 100 alternating messages must compact past the threshold.

    Old algorithm walked back counting user turns, found only 1, and walked
    the entire history — producing target_covered_count=0 and returning the
    full history reordered. With the role-agnostic algorithm, the recent slice
    is bounded by ``keep_messages`` and the rest is summarized.
    """
    _install_checkpoint_store(monkeypatch)
    _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=20, keep_messages=10),
        llm_service=llm,
    )

    history = _sub_agent_history(num_assistant_pairs=50)
    assert len(history) == 102  # 1 system + 1 user + 100 assistant/tool
    assert sum(1 for m in history if m.get("role") == "user") == 1

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_sub_one_user",
        seq_map=_seq_map(history),
    )

    # Compaction occurred — original 102 msgs collapsed to system + summary + tail
    assert len(pruned) < 30
    assert len(llm.prompts) == 1

    # System message preserved at the front
    assert pruned[0]["content"] == "You are a sub-agent."
    # Summary present
    assert any(_is_summary_message(m) for m in pruned)
    # Last messages match the most recent input messages (tool-boundary may extend)
    tail_contents = [m.get("content") for m in pruned[-10:]]
    expected_tail = [m.get("content") for m in history[-10:]]
    assert tail_contents == expected_tail


@pytest.mark.asyncio
async def test_main_agent_history_with_many_user_turns_compacts(monkeypatch):
    _install_checkpoint_store(monkeypatch)
    _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=20, keep_messages=10),
        llm_service=llm,
    )

    history = _main_agent_history(num_user_turns=5, total_messages=95)
    assert len(history) > 50

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_main_many_users",
        seq_map=_seq_map(history),
    )

    assert len(pruned) < 30
    assert len(llm.prompts) == 1
    assert any(_is_summary_message(m) for m in pruned)


def test_calculate_recent_count_extends_split_left_across_assistant_tool_pair():
    """Direct unit test on _calculate_recent_count with a tool-boundary case.

    With target=4 and 11 conversation messages, the natural split is at
    position 7 (a tool result). The walker bumps the split LEFT to position 6
    (the assistant_with_tool_calls), landing on a clean boundary so the
    assistant+tool pair is fully in the recent slice rather than split.
    """
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=10, keep_messages=4),
        llm_service=None,
    )
    messages = [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {"role": "assistant", "content": "a3"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc1", "function": {"name": "f", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "tc1", "content": "t1"},
        {"role": "assistant", "content": "a4_followup"},
        {"role": "user", "content": "u4"},
        {"role": "assistant", "content": "a5"},
    ]
    count = manager._calculate_recent_count(messages)
    # Natural split at len-target = 11-4 = 7 lands on the tool message, so the
    # walker shifts left by 1 onto the assistant_with_tool_calls (split=6).
    # That boundary is clean (messages[5] is a plain assistant, no tool_calls).
    assert count == 5
    recent = messages[-count:]
    # The assistant_with_tool_calls and its tool result must both be in recent.
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in recent)
    assert any(m.get("role") == "tool" for m in recent)
    # The plain assistant before the pair stays in OLD (gets summarized).
    assert messages[5] not in recent


@pytest.mark.asyncio
async def test_tool_boundary_protection_keeps_assistant_and_tool_paired(monkeypatch):
    """End-to-end: recent slice from full compaction never orphans a tool message."""
    _install_checkpoint_store(monkeypatch)
    _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=10, keep_messages=4),
        llm_service=llm,
    )

    history = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
        {"role": "user", "content": "u3"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "tc1", "function": {"name": "f", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "tc1", "content": "t1"},
        {"role": "assistant", "content": "a4"},
        {"role": "user", "content": "u4"},
        {"role": "assistant", "content": "a5"},
    ]

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_tool_boundary",
        seq_map=_seq_map(history),
    )

    pruned_contents = [(m.get("role"), m.get("content"), m.get("tool_calls")) for m in pruned]
    has_tool_call_assistant = any(role in ("assistant",) and tc for role, _, tc in pruned_contents)
    has_orphan_tool = (
        any(getattr(m.get("role"), "value", m.get("role")) == "tool" for m in pruned) and not has_tool_call_assistant
    )
    assert not has_orphan_tool, "tool message rendered without its assistant tool_calls"


@pytest.mark.asyncio
async def test_history_at_threshold_is_returned_as_is(monkeypatch):
    """History exactly at max_conversation_messages must NOT compact."""
    _install_checkpoint_store(monkeypatch)
    captured = _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=10, keep_messages=4),
        llm_service=llm,
    )

    history = _main_agent_history(num_user_turns=3, total_messages=9)
    assert len(history) == 10  # 1 system + 9 body

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_at_threshold",
        seq_map=_seq_map(history),
    )

    assert pruned == history
    assert llm.prompts == []
    # No visibility event when no compaction happened
    assert _visibility_events(captured) == []


@pytest.mark.asyncio
async def test_history_one_message_over_threshold_compacts_to_target(monkeypatch):
    _install_checkpoint_store(monkeypatch)
    _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=10, keep_messages=4),
        llm_service=llm,
    )

    history = _main_agent_history(num_user_turns=3, total_messages=11)
    assert len(history) == 12

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_just_over",
        seq_map=_seq_map(history),
    )

    assert len(llm.prompts) == 1
    # 1 system + 1 summary + tail (target=4, possibly extended for tool boundary)
    body_count = len([m for m in pruned if not _is_summary_message(m) and m.get("role") != "system"])
    assert body_count <= 6  # target=4 + small tool-boundary slack


@pytest.mark.asyncio
async def test_summarize_even_if_under_limit_forces_compaction(monkeypatch):
    _install_checkpoint_store(monkeypatch)
    _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=50, keep_messages=4),
        llm_service=llm,
    )

    history = _main_agent_history(num_user_turns=3, total_messages=9)
    assert len(history) < 50

    untouched = await manager.manage_conversation_history(
        history,
        conversation_id="conv_under_limit",
        seq_map=_seq_map(history),
    )
    assert untouched == history
    assert llm.prompts == []

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_under_limit",
        seq_map=_seq_map(history),
        summarize_even_if_under_limit=True,
    )
    assert len(llm.prompts) == 1
    assert any(_is_summary_message(m) for m in pruned)


@pytest.mark.asyncio
async def test_first_system_anchored_other_system_msgs_in_chronological_position(monkeypatch):
    """Only the first system message anchors at index 0; the rest stay chronological.

    The first system message is the agent's role/instructions. All later
    system-role messages (refinements, etc.) belong in their original
    chronological position so the conversation flow stays coherent. When
    those refinements fall in the summarized prefix they're absorbed by the
    summary rather than yanked out of context.
    """
    _install_checkpoint_store(monkeypatch)
    _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=20, keep_messages=6),
        llm_service=llm,
    )

    refinement_recent = {
        "role": "system",
        "content": "<refinement>recent iteration</refinement>",
    }
    history: list[dict] = [{"role": "system", "content": "primary system prompt"}]
    for i in range(20):
        history.append({"role": "assistant" if i % 2 == 0 else "user", "content": f"msg {i}"})
    # Place a refinement near the end so it lands in the recent tail.
    history.append(refinement_recent)
    for i in range(20, 25):
        history.append({"role": "assistant" if i % 2 == 0 else "user", "content": f"msg {i}"})

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_refinements",
        seq_map=_seq_map(history),
    )

    # Primary system prompt anchored at index 0.
    assert pruned[0]["content"] == "primary system prompt"
    # The recent refinement message stays in its chronological position
    # (inside the recent tail), NOT lifted to the front.
    pruned_contents = [m.get("content", "") for m in pruned]
    assert refinement_recent["content"] in pruned_contents
    refinement_idx = pruned_contents.index(refinement_recent["content"])
    # It is NOT at the front — it's mixed in with the recent body.
    assert refinement_idx > 1
    # Summary message (the one that absorbs the dropped prefix) sits between
    # the anchored system prompt and the recent tail.
    summary_idx = next(i for i, m in enumerate(pruned) if _is_summary_message(m))
    assert summary_idx == 1
    assert refinement_idx > summary_idx


@pytest.mark.asyncio
async def test_visibility_event_written_for_main_agent(monkeypatch):
    _install_checkpoint_store(monkeypatch)
    captured = _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=20, keep_messages=10),
        llm_service=llm,
    )

    history = _main_agent_history(num_user_turns=5, total_messages=95)

    await manager.manage_conversation_history(
        history,
        conversation_id="conv_visibility_main",
        seq_map=_seq_map(history),
    )

    visible = _visibility_events(captured)
    assert len(visible) == 1
    event = visible[0]
    assert event["conversation_id"] == "conv_visibility_main"
    assert "Compacted" in event["content"]
    metadata = event["extra_metadata"]
    assert metadata["compacted_count"] > 0
    # Main-agent compaction surfaces at the top — no parent_call_id.
    assert event.get("parent_call_id") is None


@pytest.mark.asyncio
async def test_no_visibility_event_when_history_under_threshold(monkeypatch):
    _install_checkpoint_store(monkeypatch)
    captured = _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=50, keep_messages=10),
        llm_service=llm,
    )

    history = _main_agent_history(num_user_turns=3, total_messages=9)

    pruned = await manager.manage_conversation_history(
        history,
        conversation_id="conv_no_event",
        seq_map=_seq_map(history),
    )

    assert pruned == history
    assert llm.prompts == []
    assert _visibility_events(captured) == []


@pytest.mark.asyncio
async def test_visibility_event_nests_under_sub_agent_call_id(monkeypatch):
    """Sub-agent compaction events must carry the sub-agent's call_id as parent.

    Sub-agents pass ``persist_checkpoint=False`` so they don't overwrite the
    parent conversation's checkpoint, but the visibility event still fires
    because it's decoupled from checkpoint persistence — what surfaces in the
    timeline is independent of whether the running summary is durably stored.
    """
    _install_checkpoint_store(monkeypatch)
    captured = _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=20, keep_messages=10),
        llm_service=llm,
    )

    history = _sub_agent_history(num_assistant_pairs=50)
    sub_call_id = "subagent_call_abc"
    root_call_id = "main_call_root"

    await manager.manage_conversation_history(
        history,
        conversation_id="conv_sub_visibility",
        seq_map=_seq_map(history),
        persist_checkpoint=False,
        parent_call_id=sub_call_id,
        root_call_id=root_call_id,
    )

    visible = _visibility_events(captured)
    assert len(visible) == 1
    event = visible[0]
    assert event["parent_call_id"] == sub_call_id
    assert event["root_call_id"] == root_call_id
    assert event["extra_metadata"]["compacted_count"] > 0


def test_timeline_builder_renders_compaction_event_nested_under_sub_agent():
    """End-to-end: a system_event row with parent_call_id surfaces inside the sub-agent container.

    Real shape: the main agent (root_call_id) issues a sub_agent_request whose
    parent_call_id points at the main-agent root. The sub-agent's compaction
    event has parent_call_id = the sub-agent's call_id, so TimelineBuilder
    pulls it in when it expands the sub_agent_request's children.
    """
    main_call_id = "main_call_42"
    sub_call_id = "subagent_call_42"

    parts = [
        ConversationPartData(
            id="user_1",
            conversation_id="conv_tl",
            part_type="user",
            seq=1,
            content="invoke sub-agent",
            started_at=datetime(2026, 5, 1, 10, 0, 0, tzinfo=timezone.utc),
        ),
        ConversationPartData(
            id="agent_text_1",
            conversation_id="conv_tl",
            part_type="agent_text",
            seq=2,
            content="Calling sub-agent...",
            call_id=main_call_id,
            root_call_id=main_call_id,
            started_at=datetime(2026, 5, 1, 10, 0, 1, tzinfo=timezone.utc),
        ),
        ConversationPartData(
            id="sub_request_1",
            conversation_id="conv_tl",
            part_type="sub_agent_request",
            seq=3,
            call_id=sub_call_id,
            parent_call_id=main_call_id,
            root_call_id=main_call_id,
            tool_name="ResearchSubAgent",
            input_data={"query": "x"},
            display_metadata={"label": "Research"},
            status="completed",
            started_at=datetime(2026, 5, 1, 10, 0, 2, tzinfo=timezone.utc),
            completed_at=datetime(2026, 5, 1, 10, 0, 5, tzinfo=timezone.utc),
        ),
        ConversationPartData(
            id="sub_response_1",
            conversation_id="conv_tl",
            part_type="sub_agent_response",
            seq=4,
            call_id=sub_call_id,
            parent_call_id=main_call_id,
            root_call_id=main_call_id,
            tool_name="ResearchSubAgent",
            output_data={"answer": "found x"},
            status="completed",
            started_at=datetime(2026, 5, 1, 10, 0, 5, tzinfo=timezone.utc),
            completed_at=datetime(2026, 5, 1, 10, 0, 5, tzinfo=timezone.utc),
        ),
        ConversationPartData(
            id="ctx_compaction_visible_conv_tl_subagent_call_42_50",
            conversation_id="conv_tl",
            part_type="system_event",
            seq=5,
            content="<system_events><history_compacted_visible>"
            "Compacted 8 earlier messages into a summary"
            "</history_compacted_visible></system_events>",
            extra_metadata={
                "trigger_type": "history_compaction",
                "trigger_display": "Compacted 8 earlier messages into a summary",
                "compacted_count": 8,
                "covered_until_seq": 50,
                "show_in_timeline": True,
            },
            parent_call_id=sub_call_id,
            root_call_id=main_call_id,
            started_at=datetime(2026, 5, 1, 10, 0, 3, tzinfo=timezone.utc),
        ),
        ConversationPartData(
            id="agent_final",
            conversation_id="conv_tl",
            part_type="agent_text",
            seq=6,
            content="Done.",
            call_id=main_call_id,
            root_call_id=main_call_id,
            started_at=datetime(2026, 5, 1, 10, 0, 6, tzinfo=timezone.utc),
        ),
    ]

    messages = TimelineBuilder(parts, metrics=[]).build()

    assistant = next(m for m in messages if m.get("role") == "assistant")
    sub_agent_events = [e for e in assistant["unifiedEvents"] if e.get("call_id") == sub_call_id]
    compaction_events = [e for e in sub_agent_events if e.get("type") == "event"]
    assert len(compaction_events) == 1
    assert "Compacted 8 earlier messages" in compaction_events[0]["content"]
    assert compaction_events[0]["metadata"]["trigger_type"] == "history_compaction"


@pytest.mark.asyncio
async def test_compaction_idempotent_on_already_summarized_history(monkeypatch):
    """Calling manage_conversation_history twice on the same history must not double-write events."""
    _install_checkpoint_store(monkeypatch)
    captured = _capture_system_events(monkeypatch)

    llm = _FakeLLMService()
    manager = ConversationMemoryManager(
        config=MemoryConfig(max_conversation_messages=20, keep_messages=10),
        llm_service=llm,
    )

    history = _main_agent_history(num_user_turns=5, total_messages=95)

    await manager.manage_conversation_history(
        history,
        conversation_id="conv_idempotent",
        seq_map=_seq_map(history),
    )
    first_visible = list(_visibility_events(captured))
    assert len(first_visible) == 1

    await manager.manage_conversation_history(
        history,
        conversation_id="conv_idempotent",
        seq_map=_seq_map(history),
    )
    # Second call: checkpoint is current → no new persist → no new visibility event.
    second_visible = _visibility_events(captured)
    assert len(second_visible) == 1

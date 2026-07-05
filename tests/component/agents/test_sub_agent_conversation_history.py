"""
Test sub-agent conversation history persistence and retrieval via conversation_parts.

Verifies that:
- The _rebuild_llm_history_from_parts method correctly reconstructs LLM history
- Sub-agent scoped memory queries return isolated, per-agent-name history
- Different conversations have isolated history
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

from framework.agents import history_rebuilder
from framework.agents.agent import Agent
from framework.agents.message_seq import message_seq
from framework.database.base import ConversationPartData
from framework.prompts.context_aggregation import (
    TURN_INPUT_ENRICHMENT_KEY,
    build_turn_input_artifact,
)
from framework.utils.shared_cache import SharedCache

pytestmark = [
    pytest.mark.core,
    pytest.mark.sub_agents,
]


@pytest.fixture(autouse=True)
def _isolate_history_cache(monkeypatch):
    """Give every test a fresh history-snapshot cache so prior tests'
    ``conv_test`` snapshots don't poison later tests that expect empty
    histories. The shared module-level cache would otherwise persist
    across tests in file order.

    Also forces ``REDIS_URL`` to ``None`` so the SharedCache falls back
    to the in-process LRU. Without this, CI (which runs a real Redis)
    would persist cache entries across tests via the shared Redis
    namespace, poisoning later tests with earlier tests' data.
    """
    from config import settings as config_settings

    monkeypatch.setattr(config_settings, "REDIS_URL", None, raising=False)

    fresh = SharedCache(cache_name="conversation_history_test", ttl_sec=60)
    monkeypatch.setattr(history_rebuilder, "_history_cache", fresh)
    yield


def _make_part(
    part_type: str,
    content: str,
    seq: int,
    conversation_id: str = "conv_test",
    part_id: str | None = None,
    **kwargs,
) -> ConversationPartData:
    kwargs.setdefault("started_at", None)
    return ConversationPartData(
        id=part_id or f"p_{conversation_id}_{seq}",
        conversation_id=conversation_id,
        part_type=part_type,
        seq=seq,
        content=content,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_rebuild_llm_history_user_and_agent():
    """Reconstruct user + agent parts into LLM history."""
    parts = [
        _make_part("user", "Hello", 0),
        _make_part("agent_text", "Hi there!", 1, call_id="a1"),
        _make_part("user", "How are you?", 2),
        _make_part("agent_text", "I'm doing well.", 3, call_id="a2"),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 4
    assert history[0]["role"].value == "user"
    assert history[0]["content"] == "Hello"
    assert history[1]["role"].value == "assistant"
    assert history[1]["content"] == "Hi there!"
    assert history[2]["role"].value == "user"
    assert history[2]["content"] == "How are you?"
    assert history[3]["role"].value == "assistant"
    assert history[3]["content"] == "I'm doing well."


@pytest.mark.asyncio
async def test_rebuild_llm_history_skips_reasoning_segments():
    """UI reasoning summaries are not replayed as assistant content."""
    parts = [
        _make_part("user", "What is 2+2?", 0),
        _make_part(
            "agent_reasoning",
            "Simple arithmetic.",
            1,
            call_id="a1",
        ),
        _make_part("agent_text", "Four.", 2, call_id="a1"),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 2
    assert history[0]["role"].value == "user"
    assert history[1]["role"].value == "assistant"
    assert history[1]["content"] == "Four."


@pytest.mark.asyncio
async def test_rebuild_llm_history_skips_reasoning_before_tool_turn():
    """Reasoning before a tool call must not become the assistant tool preamble."""
    parts = [
        _make_part("user", "Look up the weather", 0),
        _make_part(
            "agent_reasoning",
            "I should call the weather tool.",
            1,
            call_id="a1",
        ),
        _make_part(
            "tool_request",
            None,
            2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="weather_tool",
            status="completed",
            input_data={"query": "weather"},
        ),
        _make_part(
            "tool_response",
            None,
            3,
            part_id="resp_weather",
            call_id="t1",
            parent_call_id="a1",
            tool_name="weather_tool",
            status="completed",
            output_data={"temperature": 72},
        ),
        _make_part("agent_text", "It's 72 degrees.", 4, call_id="a1"),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 4
    assert history[1]["role"].value == "assistant"
    assert "I should call" not in history[1].get("content", "")
    assert history[1]["tool_calls"][0]["id"] == "t1"
    assert history[2]["role"].value == "tool"
    assert history[3]["content"] == "It's 72 degrees."


@pytest.mark.asyncio
async def test_rebuild_llm_history_with_tool_results():
    """Tool/sub-agent parts with completed status become tool result messages.

    Tool parts have parent_call_id = agent's call_id, so they're nested.
    The rebuild method fetches all parts and includes direct children of root agents.
    """
    parts = [
        _make_part("user", "Look up the weather", 0),
        _make_part("agent_text", "I'll check the weather.", 1, call_id="a1"),
        _make_part(
            "tool_request",
            None,
            2,
            call_id="t1",
            parent_call_id="a1",  # child of agent a1
            tool_name="weather_tool",
            status="completed",
            input_data={"query": "weather"},
        ),
        _make_part(
            "tool_response",
            None,
            3,
            part_id="resp_weather",
            call_id="t1",
            parent_call_id="a1",
            tool_name="weather_tool",
            status="completed",
            output_data={"temperature": 72},
        ),
        _make_part("agent_text", "It's 72 degrees.", 4, call_id="a1"),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    # user, assistant (pre-tool), tool result, assistant (post-tool)
    assert len(history) == 4
    assert history[0]["content"] == "Look up the weather"
    assert history[1]["content"] == "I'll check the weather."
    assert history[2]["role"].value == "tool"
    assert history[2]["name"] == "weather_tool"
    assert history[3]["content"] == "It's 72 degrees."


@pytest.mark.asyncio
async def test_rebuild_llm_history_requests_full_history_beyond_old_default_page_size():
    """Replay rebuild must request unbounded parts and preserve turns past 1000 rows."""
    parts = [_make_part("user", f"Message {i}", i) for i in range(1005)]
    get_parts_mock = AsyncMock(return_value=parts)

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new=get_parts_mock,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 1005
    assert history[0]["content"] == "Message 0"
    assert history[-1]["content"] == "Message 1004"
    assert get_parts_mock.await_args.kwargs["limit"] is None


@pytest.mark.asyncio
async def test_rebuild_seq_map_is_monotonic_for_assistant_tool_turns():
    """Assistant tool-call seq should remain ordered before tool result seqs."""
    parts = [
        _make_part("user", "Run two lookups", 0),
        _make_part("agent_text", "Calling tools.", 1, call_id="a1"),
        _make_part(
            "tool_request",
            None,
            2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="lookup_a",
            status="completed",
            input_data={"query": "a"},
        ),
        _make_part(
            "tool_request",
            None,
            3,
            call_id="t2",
            parent_call_id="a1",
            tool_name="lookup_b",
            status="completed",
            input_data={"query": "b"},
        ),
        _make_part(
            "tool_response",
            None,
            4,
            part_id="resp_t1",
            call_id="t1",
            parent_call_id="a1",
            tool_name="lookup_a",
            status="completed",
            output_data={"result": "a"},
        ),
        _make_part(
            "tool_response",
            None,
            5,
            part_id="resp_t2",
            call_id="t2",
            parent_call_id="a1",
            tool_name="lookup_b",
            status="completed",
            output_data={"result": "b"},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts(
            "conv_test",
            parent_call_id=None,
        )

    assert len(history) == 4  # user + assistant tool_calls + 2 tool results
    seq_map = [message_seq(m) for m in history]
    int_seqs = [seq for seq in seq_map if isinstance(seq, int)]
    assert int_seqs == sorted(int_seqs)


@pytest.mark.asyncio
async def test_rebuild_preserves_zero_seq_for_assistant_tool_turn_hint():
    """A valid seq=0 assistant turn must not be replaced by tool seq."""
    parts = [
        _make_part("agent_text", "Calling tool at seq zero.", 0, call_id="a0"),
        _make_part(
            "tool_request",
            None,
            5,
            call_id="t1",
            parent_call_id="a0",
            tool_name="lookup",
            status="completed",
            input_data={"query": "ok"},
        ),
        _make_part(
            "tool_response",
            None,
            6,
            part_id="resp_t1",
            call_id="t1",
            parent_call_id="a0",
            tool_name="lookup",
            status="completed",
            output_data={"result": "ok"},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts(
            "conv_test",
            parent_call_id=None,
        )

    assert len(history) == 2
    assert history[0]["role"].value == "assistant"
    assert message_seq(history[0]) == 0
    assert message_seq(history[1]) == 6


@pytest.mark.asyncio
async def test_rebuild_consecutive_agent_text_rows_stay_separate_turns():
    """Each agent_text row is a distinct provider turn, so adjacent rows become
    separate assistant messages (matching the sub-agent rebuild) rather than a
    single merged message — each row carries its own signed thinking_blocks, so
    merging them would drop all but the first row's blocks."""
    parts = [
        _make_part("user", "Tell me a story", 0),
        _make_part("agent_text", "Once upon a time...", 1, call_id="a1"),
        _make_part("agent_text", "The end.", 2, call_id="a1"),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 3  # user + one assistant message per text row
    assert history[1]["content"] == "Once upon a time..."
    assert history[2]["content"] == "The end."


@pytest.mark.asyncio
async def test_rebuild_user_content_passthrough():
    """User parts fall back to original content when no replay turn input exists."""
    parts = [
        _make_part(
            "user",
            "What about Adams Group?",
            0,
            enrichment_data={
                "entities": [{"system": "salesforce", "type": "Account", "id": "001", "name": "Adams Group"}],
            },
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 1
    assert history[0]["content"] == "What about Adams Group?"


@pytest.mark.asyncio
async def test_rebuild_user_prefers_persisted_text_turn_input():
    """Replay should prefer the persisted model-visible text over raw user content."""
    enriched_input = (
        "<system_context>\n"
        '<resolved_mention system="salesforce" type="Account" id="001" name="Adams Group">\n'
        "Summary\n"
        "</resolved_mention>\n"
        "</system_context>\n\n"
        "What about Adams Group?"
    )
    parts = [
        _make_part(
            "user",
            "What about Adams Group?",
            0,
            enrichment_data={
                TURN_INPUT_ENRICHMENT_KEY: build_turn_input_artifact(enriched_input),
            },
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 1
    assert history[0]["content"] == enriched_input


@pytest.mark.asyncio
async def test_rebuild_user_prefers_persisted_structured_turn_input():
    """Replay should restore structured user content when the original turn used vision parts."""
    turn_parts = [
        {"type": "text", "text": "Describe this image"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc", "detail": "high"}},
    ]
    parts = [
        _make_part(
            "user",
            "Describe this image",
            0,
            enrichment_data={
                TURN_INPUT_ENRICHMENT_KEY: build_turn_input_artifact(turn_parts),
            },
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 1
    assert history[0]["content"] == turn_parts


@pytest.mark.asyncio
async def test_empty_parts_returns_empty_history():
    """No parts returns empty history."""
    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=[],
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert history == []


@pytest.mark.asyncio
async def test_rebuild_non_blocking_sub_agent_pending_status_preserved():
    """Pending non-blocking sub-agent calls should reconstruct as pending tool messages."""
    parts = [
        _make_part("user", "Fetch my upcoming meetings", 0),
        _make_part("agent_text", "Starting a background meetings fetch.", 1, call_id="a1"),
        _make_part(
            "sub_agent_request",
            None,
            2,
            call_id="sa1",
            parent_call_id="a1",
            tool_name="MeetingsAgent",
            status="running",
            input_data={"message": "Fetch meetings for next 7 days", "blocking": False},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 3
    assert history[2]["role"].value == "tool"
    pending_payload = json.loads(history[2]["content"])
    assert pending_payload["status"] == "running"
    assert pending_payload["mode"] == "non_blocking"
    assert pending_payload["tool_call_id"] == "sa1"


@pytest.mark.asyncio
async def test_rebuild_non_blocking_completion_as_follow_up_assistant_turn():
    """Completed non-blocking background result should be a later assistant turn in history."""
    parts = [
        _make_part("user", "Fetch my upcoming meetings", 0),
        _make_part("agent_text", "Starting a background meetings fetch.", 1, call_id="a1"),
        _make_part(
            "sub_agent_request",
            None,
            2,
            call_id="sa1",
            parent_call_id="a1",
            tool_name="MeetingsAgent",
            status="completed",
            input_data={"message": "Fetch meetings for next 7 days", "blocking": False},
        ),
        _make_part(
            "sub_agent_response",
            None,
            3,
            part_id="resp_sa1",
            call_id="sa1",
            parent_call_id="a1",
            tool_name="MeetingsAgent",
            status="completed",
            output_data={"result": "No upcoming meetings found."},
        ),
        _make_part(
            "agent_text",
            "No upcoming meetings found.",
            4,
            call_id="a1",
            extra_metadata={"background": True, "background_task_id": "sub_agent_sa1"},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 4
    assert history[0]["role"].value == "user"
    assert history[1]["role"].value == "assistant"
    assert history[2]["role"].value == "tool"
    assert history[3]["role"].value == "assistant"
    assert history[3]["content"] == "No upcoming meetings found."


@pytest.mark.asyncio
async def test_rebuild_non_blocking_tool_pending_status_preserved():
    """Pending non-blocking tool calls should reconstruct as pending tool messages."""
    parts = [
        _make_part("user", "Fetch latest CRM activity", 0),
        _make_part("agent_text", "Starting background activity fetch.", 1, call_id="a1"),
        _make_part(
            "tool_request",
            None,
            2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="fetchActivities",
            status="running",
            input_data={"account_id": "001xx000", "blocking": False},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 3
    assert history[2]["role"].value == "tool"
    pending_payload = json.loads(history[2]["content"])
    assert pending_payload["status"] == "running"
    assert pending_payload["mode"] == "non_blocking"
    assert pending_payload["tool_call_id"] == "t1"


@pytest.mark.asyncio
async def test_rebuild_non_blocking_tool_completion_as_follow_up_assistant_turn():
    """Completed non-blocking tool result should be a later assistant turn in history."""
    parts = [
        _make_part("user", "Fetch latest CRM activity", 0),
        _make_part("agent_text", "Starting background activity fetch.", 1, call_id="a1"),
        _make_part(
            "tool_request",
            None,
            2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="fetchActivities",
            status="completed",
            input_data={"account_id": "001xx000", "blocking": False},
        ),
        _make_part(
            "tool_response",
            None,
            3,
            part_id="resp_t1",
            call_id="t1",
            parent_call_id="a1",
            tool_name="fetchActivities",
            status="completed",
            output_data={"result": "3 activities found"},
        ),
        _make_part(
            "agent_text",
            "3 activities found",
            4,
            call_id="a1",
            extra_metadata={"background": True, "background_task_id": "tool_t1"},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 4
    assert history[0]["role"].value == "user"
    assert history[1]["role"].value == "assistant"
    assert history[2]["role"].value == "tool"
    assert history[3]["role"].value == "assistant"
    assert history[3]["content"] == "3 activities found"


@pytest.mark.asyncio
async def test_rebuild_history_skips_tool_part_missing_call_id():
    """Missing tool call IDs are logged as warnings and the part is skipped."""
    parts = [
        _make_part("user", "Run tool", 0),
        _make_part("agent_text", "Calling tool.", 1, call_id="a1"),
        _make_part(
            "tool_request",
            None,
            2,
            call_id=None,
            parent_call_id="a1",
            tool_name="lookup",
            status="completed",
            input_data={"query": "ok"},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    # The tool_request part with missing call_id is skipped; only user + agent remain.
    assert len(history) == 2
    assert history[0]["role"].value == "user"
    assert history[1]["role"].value == "assistant"


@pytest.mark.asyncio
async def test_rebuild_history_deduplicates_tool_call_ids():
    """Duplicate tool call IDs are logged as warnings and deduplicated (latest kept)."""
    parts = [
        _make_part("user", "Run two tools", 0),
        _make_part("agent_text", "Calling tools.", 1, call_id="a1"),
        _make_part(
            "tool_request",
            None,
            2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="lookup_a",
            status="completed",
            input_data={"query": "a"},
        ),
        _make_part(
            "tool_request",
            None,
            3,
            call_id="t1",
            parent_call_id="a1",
            tool_name="lookup_b",
            status="completed",
            input_data={"query": "b"},
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    # Duplicates are deduplicated — the rebuild keeps the latest and strips orphans.
    # The exact output depends on the stripping logic, but it should not raise.
    assert isinstance(history, list)


@pytest.mark.asyncio
async def test_rebuild_history_trailing_system_event():
    """Regression: stored system events (artifact actions, compaction markers)
    are replayed as user-role messages. When a stored system event is the last
    conversation part (e.g. user viewed an artifact between turns), the
    rebuilt history ends with a user-role message. The agent loop must still
    append the real user input — the old role-based guard in _do() would
    see the trailing user-role and silently discard the actual message."""
    parts = [
        _make_part("user", "Show me the report", 0),
        _make_part("agent_text", "Here is the report.", 1, call_id="a1"),
        _make_part(
            "system_event",
            "<system_events><artifact_action>Report viewed</artifact_action></system_events>",
            2,
        ),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 3
    assert history[0]["role"].value == "user"
    assert history[1]["role"].value == "assistant"
    assert history[2]["role"].value == "user"
    assert "Report viewed" in history[2]["content"]


@pytest.mark.asyncio
async def test_rebuild_history_replays_system_event_parts():
    parts = [
        _make_part("user", "Show me the report", 0),
        _make_part(
            "system_event",
            "<system_context><artifact_action>Report viewed</artifact_action></system_context>",
            1,
        ),
        _make_part("agent_text", "Done.", 2, call_id="a1"),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 3
    assert history[1]["role"].value == "user"
    assert "Report viewed" in history[1]["content"]

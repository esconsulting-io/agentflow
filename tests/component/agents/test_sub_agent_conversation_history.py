"""
Test sub-agent conversation history persistence and retrieval via conversation_parts.

Verifies that:
- The _rebuild_llm_history_from_parts method correctly reconstructs LLM history
- Sub-agent scoped memory queries return isolated, per-agent-name history
- Different conversations have isolated history
"""

import pytest
import json
from unittest.mock import AsyncMock, patch

pytestmark = [
    pytest.mark.core,
    pytest.mark.sub_agents,
]

from framework.agents.agent import Agent
from framework.database.base import ConversationPartData
from framework.utils.datetime_utils import utc_now_naive


def _make_part(
    part_type: str,
    content: str,
    seq: int,
    conversation_id: str = "conv_test",
    **kwargs,
) -> ConversationPartData:
    return ConversationPartData(
        part_id=f"p_{conversation_id}_{seq}",
        conversation_id=conversation_id,
        part_type=part_type,
        seq=seq,
        content=content,
        started_at=utc_now_naive(),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_rebuild_llm_history_user_and_agent():
    """Reconstruct user + agent parts into LLM history."""
    parts = [
        _make_part("user", "Hello", 0),
        _make_part("agent", "Hi there!", 1, call_id="a1"),
        _make_part("user", "How are you?", 2),
        _make_part("agent", "I'm doing well.", 3, call_id="a2"),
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
async def test_rebuild_llm_history_with_tool_results():
    """Tool/sub-agent parts with completed status become tool result messages.

    Tool parts have parent_call_id = agent's call_id, so they're nested.
    The rebuild method fetches all parts and includes direct children of root agents.
    """
    parts = [
        _make_part("user", "Look up the weather", 0),
        _make_part("agent", "I'll check the weather.", 1, call_id="a1"),
        _make_part(
            "tool", None, 2,
            call_id="t1",
            parent_call_id="a1",  # child of agent a1
            tool_name="weather_tool",
            status="completed",
            output_data={"temperature": 72},
        ),
        _make_part("agent", "It's 72 degrees.", 3, call_id="a1"),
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
async def test_rebuild_seq_map_is_monotonic_for_assistant_tool_turns():
    """Assistant tool-call seq should remain ordered before tool result seqs."""
    parts = [
        _make_part("user", "Run two lookups", 0),
        _make_part("agent", "Calling tools.", 1, call_id="a1"),
        _make_part(
            "tool", None, 2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="lookup_a",
            status="completed",
            output_data={"result": "a"},
        ),
        _make_part(
            "tool", None, 3,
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
        history, seq_map = await Agent._rebuild_llm_history_from_parts(
            "conv_test",
            parent_call_id=None,
            include_seq_map=True,
        )

    assert len(history) == 4  # user + assistant tool_calls + 2 tool results
    int_seqs = [seq for seq in seq_map if isinstance(seq, int)]
    assert int_seqs == sorted(int_seqs)


@pytest.mark.asyncio
async def test_rebuild_preserves_zero_seq_for_assistant_tool_turn_hint():
    """A valid seq=0 assistant turn must not be replaced by tool seq."""
    parts = [
        _make_part("agent", "Calling tool at seq zero.", 0, call_id="a0"),
        _make_part(
            "tool", None, 5,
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
        history, seq_map = await Agent._rebuild_llm_history_from_parts(
            "conv_test",
            parent_call_id=None,
            include_seq_map=True,
        )

    assert len(history) == 2
    assert history[0]["role"].value == "assistant"
    assert seq_map[0] == 0
    assert seq_map[1] == 5


@pytest.mark.asyncio
async def test_rebuild_consecutive_agent_segments_merged():
    """Multiple consecutive agent segments with the same call_id merge into one message."""
    parts = [
        _make_part("user", "Tell me a story", 0),
        _make_part("agent", "Once upon a time...", 1, call_id="a1"),
        _make_part("agent", "The end.", 2, call_id="a1"),
    ]

    with patch(
        "framework.services.conversation_service.ConversationService.get_conversation_parts",
        new_callable=AsyncMock,
        return_value=parts,
    ):
        history = await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

    assert len(history) == 2  # user + one merged assistant
    assert history[1]["content"] == "Once upon a time...\n\nThe end."


@pytest.mark.asyncio
async def test_rebuild_user_content_passthrough():
    """User parts use original content as-is (enrichment_data is metadata only)."""
    parts = [
        _make_part(
            "user", "What about Adams Group?", 0,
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
    # Original content passed through without enrichment composition
    assert history[0]["content"] == "What about Adams Group?"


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
        _make_part("agent", "Starting a background meetings fetch.", 1, call_id="a1"),
        _make_part(
            "sub_agent", None, 2,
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
async def test_rebuild_non_blocking_completion_as_followup_assistant_turn():
    """Completed non-blocking background result should be a later assistant turn in history."""
    parts = [
        _make_part("user", "Fetch my upcoming meetings", 0),
        _make_part("agent", "Starting a background meetings fetch.", 1, call_id="a1"),
        _make_part(
            "sub_agent", None, 2,
            call_id="sa1",
            parent_call_id="a1",
            tool_name="MeetingsAgent",
            status="completed",
            input_data={"message": "Fetch meetings for next 7 days", "blocking": False},
            output_data={"result": "No upcoming meetings found."},
        ),
        _make_part(
            "agent", "No upcoming meetings found.", 3,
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
        _make_part("agent", "Starting background activity fetch.", 1, call_id="a1"),
        _make_part(
            "tool", None, 2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="fetchActivities",
            status="processing",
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
    assert pending_payload["status"] == "processing"
    assert pending_payload["mode"] == "non_blocking"
    assert pending_payload["tool_call_id"] == "t1"


@pytest.mark.asyncio
async def test_rebuild_non_blocking_tool_completion_as_followup_assistant_turn():
    """Completed non-blocking tool result should be a later assistant turn in history."""
    parts = [
        _make_part("user", "Fetch latest CRM activity", 0),
        _make_part("agent", "Starting background activity fetch.", 1, call_id="a1"),
        _make_part(
            "tool", None, 2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="fetchActivities",
            status="completed",
            input_data={"account_id": "001xx000", "blocking": False},
            output_data={"result": "3 activities found"},
        ),
        _make_part(
            "agent", "3 activities found", 3,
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
async def test_rebuild_history_fails_when_tool_part_missing_call_id():
    """Missing tool call IDs are invariant violations and must fail loudly."""
    parts = [
        _make_part("user", "Run tool", 0),
        _make_part("agent", "Calling tool.", 1, call_id="a1"),
        _make_part(
            "tool", None, 2,
            call_id=None,
            parent_call_id="a1",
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
        with pytest.raises(ValueError, match="missing call_id"):
            await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)


@pytest.mark.asyncio
async def test_rebuild_history_fails_on_duplicate_tool_call_ids():
    """Duplicate tool call IDs in reconstructed turns are rejected."""
    parts = [
        _make_part("user", "Run two tools", 0),
        _make_part("agent", "Calling tools.", 1, call_id="a1"),
        _make_part(
            "tool", None, 2,
            call_id="t1",
            parent_call_id="a1",
            tool_name="lookup_a",
            status="completed",
            output_data={"result": "a"},
        ),
        _make_part(
            "tool", None, 3,
            call_id="t1",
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
        with pytest.raises(ValueError, match="duplicate assistant tool call id"):
            await Agent._rebuild_llm_history_from_parts("conv_test", parent_call_id=None)

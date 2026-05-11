"""Unit tests for ``search_past_conversations``."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context, set_agent_id, set_full_context, set_tenant_context
from framework.database.base import ConversationData, ConversationRecallMatch
from framework.exceptions import ToolError
from tools.conversations import search_past_conversations as spc

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _set_full_user_agent_context():
    set_full_context(bearer_token=None, tenant_id="t1", user_id="u1", agent_id="MainAgent")
    yield
    clear_context()


def _make_conversation(conv_id: str, title: str = "Renewal chat") -> ConversationData:
    now = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc).replace(tzinfo=None)
    return ConversationData(
        id=conv_id,
        user_id="u1",
        agent_id="MainAgent",
        title=title,
        created_at=now,
        updated_at=now,
    )


def _make_match(conv_id: str, *, anchor_seq: int = 11, score: float = 0.42, title: str = "Renewal chat"):
    return ConversationRecallMatch(
        conversation=_make_conversation(conv_id, title=title),
        anchor_seq=anchor_seq,
        score=score,
    )


_HISTORY = [
    {"role": "user", "content": "When does Acme renewal close?"},
    {"role": "assistant", "content": "Acme renewal closes Q3 this year."},
    {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": '{"q":"renewal"}'}}
        ],
    },
    {"role": "tool", "name": "lookup", "content": "Acme: renewal=2026-09-30"},
    {"role": "assistant", "content": "Confirmed: 2026-09-30."},
]
_SEQ_MAP = [10, 11, 12, 13, 14]


async def test_blank_query_raises_tool_error():
    with pytest.raises(ToolError, match="query is required"):
        await spc.search_past_conversations("   ")


async def test_missing_user_id_raises_tool_error():
    # set_full_context rejects None user_id, so unset it directly via tenant
    # context (which accepts an optional user_id).
    set_tenant_context("t1", None)
    set_agent_id("MainAgent")
    with pytest.raises(ToolError, match="user_id"):
        await spc.search_past_conversations("anything")


async def test_missing_agent_id_raises_tool_error():
    set_full_context(bearer_token=None, tenant_id="t1", user_id="u1", agent_id=None)
    with pytest.raises(ToolError, match="agent_id"):
        await spc.search_past_conversations("anything")


async def test_no_candidates_returns_plain_string_sentinel():
    with patch.object(
        spc.ConversationService,
        "search_conversations_for_recall",
        new=AsyncMock(return_value=[]),
    ) as mock_search:
        result = await spc.search_past_conversations("renewal")

    assert isinstance(result, str)
    assert result == spc._EMPTY_CONTEXT
    mock_search.assert_awaited_once()
    # Verify agent_id is threaded through.
    _, kwargs = mock_search.call_args
    assert kwargs["agent_id"] == "MainAgent"
    assert kwargs["user_id"] == "u1"


async def test_returns_plain_string_not_dict_and_includes_seq_prefix():
    match = _make_match("conv_abc", anchor_seq=11)
    rebuild = AsyncMock(return_value=(_HISTORY, _SEQ_MAP))

    with (
        patch.object(
            spc.ConversationService,
            "search_conversations_for_recall",
            new=AsyncMock(return_value=[match]),
        ),
        patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild),
    ):
        result = await spc.search_past_conversations("renewal")

    assert isinstance(result, str)
    assert '[Conversation] title="Renewal chat" id="conv_abc"' in result
    # Each rendered message line carries the underlying part seq from the seq_map.
    assert "[seq:10 | User] When does Acme renewal close?" in result
    assert "[seq:11 | Assistant] Acme renewal closes Q3 this year." in result
    assert "[seq:12 | Tool:lookup]" in result
    assert "[seq:13 | ToolResult:lookup] Acme: renewal=2026-09-30" in result


async def test_history_rebuild_failure_is_logged_and_skipped():
    match = _make_match("conv_bad")
    rebuild = AsyncMock(side_effect=RuntimeError("broken"))

    with (
        patch.object(
            spc.ConversationService,
            "search_conversations_for_recall",
            new=AsyncMock(return_value=[match]),
        ),
        patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild),
    ):
        result = await spc.search_past_conversations("renewal")

    assert result == spc._EMPTY_CONTEXT


async def test_passes_agent_id_filter_to_service():
    set_full_context(bearer_token=None, tenant_id="t1", user_id="u1", agent_id="SubAgentX")
    with patch.object(
        spc.ConversationService,
        "search_conversations_for_recall",
        new=AsyncMock(return_value=[]),
    ) as mock_search:
        await spc.search_past_conversations("anything")

    _, kwargs = mock_search.call_args
    assert kwargs["agent_id"] == "SubAgentX"


async def test_anchor_seq_from_match_drives_window():
    """The window centres on the FTS-ranked anchor seq from the recall layer,
    not on an in-Python search of the rebuilt history. With anchor_seq=14
    (the last seq) we expect the window to land at the end of the history."""
    history = [{"role": "user", "content": f"msg {i}"} for i in range(20)]
    seq_map = list(range(20))
    match = _make_match("conv_window", anchor_seq=18)
    rebuild = AsyncMock(return_value=(history, seq_map))

    with (
        patch.object(
            spc.ConversationService,
            "search_conversations_for_recall",
            new=AsyncMock(return_value=[match]),
        ),
        patch("framework.agents.agent.Agent._rebuild_llm_history_from_parts", new=rebuild),
    ):
        result = await spc.search_past_conversations("anything")

    # Window is ±5 around anchor_seq=18 → seqs 13..19
    assert "[seq:13 | User] msg 13" in result
    assert "[seq:19 | User] msg 19" in result
    # seq 12 and below should be excluded.
    assert "[seq:12 | User] msg 12" not in result

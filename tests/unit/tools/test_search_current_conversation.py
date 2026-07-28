"""Contract tests for exact current-conversation recall."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import clear_context
from framework.database.base import ConversationData, ConversationRecallMatch
from framework.exceptions import ToolError
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _tool_context():
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-1",
        user_id=canonical_test_user_id("user-1"),
        agent_id="ResearchAgent",
    )
    yield
    clear_context()


def _runtime():
    return build_tool_runtime_context(
        call_id="search-current-call",
        conversation_id="conv-current",
        user_id=canonical_test_user_id("user-1"),
        agent_id="ResearchAgent",
    )


def _match() -> ConversationRecallMatch:
    now = datetime(2026, 7, 27, tzinfo=timezone.utc).replace(tzinfo=None)
    return ConversationRecallMatch(
        conversation=ConversationData(
            id="conv-current",
            user_id=canonical_test_user_id("user-1"),
            agent_id="MainAgent",
            title="Current chat",
            created_at=now,
            updated_at=now,
        ),
        anchor_seq=3,
        score=0.5,
    )


async def test_search_current_conversation_rejects_blank_query():
    from tools.conversations.search_current_conversation import search_current_conversation

    with pytest.raises(ToolError, match="query is required"):
        await search_current_conversation("  ", runtime=_runtime())


async def test_search_current_conversation_surfaces_reconstruction_failure():
    from tools.conversations import search_current_conversation as current_search

    with (
        patch.object(
            current_search.ConversationService,
            "search_conversations_for_recall",
            new=AsyncMock(return_value=[_match()]),
        ),
        patch.object(
            current_search,
            "render_current_conversation_recall",
            new=AsyncMock(return_value=""),
        ),
        pytest.raises(ToolError, match="could not be reconstructed") as exc_info,
    ):
        await current_search.search_current_conversation("renewal", runtime=_runtime())

    assert exc_info.value.is_retryable is True
    assert exc_info.value.error_type == "CONVERSATION_RECALL_FAILED"


async def test_search_current_conversation_passes_all_ranked_anchors_to_renderer():
    from tools.conversations import search_current_conversation as current_search

    matches = [_match(), _match().model_copy(update={"anchor_seq": 100, "score": 0.4})]
    search = AsyncMock(return_value=matches)
    render = AsyncMock(return_value="recalled both windows")
    with (
        patch.object(current_search.ConversationService, "search_conversations_for_recall", new=search),
        patch.object(current_search, "render_current_conversation_recall", new=render),
    ):
        result = await current_search.search_current_conversation("renewal", runtime=_runtime())

    assert result == "recalled both windows"
    assert search.await_args.kwargs["limit"] == 5
    assert render.await_args.args == (matches,)

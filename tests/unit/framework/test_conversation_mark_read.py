"""Unit tests for ConversationService.mark_read.

Mocks the grant store's ``mark_conversation_read`` method to verify the
service-layer contract: pass-through of conversation_id + user_id, datetime
return, ``None`` on missing/non-owned. The adapter's actual SQL behavior
(owner-vs-trigger scoping, RETURNING semantics) is exercised by the endpoint
test in ``tests/component/endpoints/test_conversations_endpoint.py``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from agentflow_core.conversation_management.conversation_service import ConversationService


async def test_mark_read_returns_timestamp_on_success():
    stamped = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
    mock_db = AsyncMock()
    mock_db.mark_conversation_read = AsyncMock(return_value=stamped)

    with (
        patch(
            "agentflow_core.conversation_management.conversation_service.ConversationGrantStore", return_value=mock_db
        ),
        patch(
            "agentflow_core.conversation_management.conversation_service.get_database",
            new=AsyncMock(return_value=mock_db),
        ),
    ):
        result = await ConversationService.mark_read("conv_1", "auth0|user_a")

    assert result == stamped
    mock_db.mark_conversation_read.assert_awaited_once_with("conv_1", "auth0|user_a", scope_partition_key=None)


async def test_mark_read_returns_none_when_not_owned():
    mock_db = AsyncMock()
    mock_db.mark_conversation_read = AsyncMock(return_value=None)

    with (
        patch(
            "agentflow_core.conversation_management.conversation_service.ConversationGrantStore", return_value=mock_db
        ),
        patch(
            "agentflow_core.conversation_management.conversation_service.get_database",
            new=AsyncMock(return_value=mock_db),
        ),
    ):
        result = await ConversationService.mark_read("conv_1", "auth0|user_b")

    assert result is None
    mock_db.mark_conversation_read.assert_awaited_once_with("conv_1", "auth0|user_b", scope_partition_key=None)


async def test_mark_read_returns_none_when_missing():
    mock_db = AsyncMock()
    mock_db.mark_conversation_read = AsyncMock(return_value=None)

    with (
        patch(
            "agentflow_core.conversation_management.conversation_service.ConversationGrantStore", return_value=mock_db
        ),
        patch(
            "agentflow_core.conversation_management.conversation_service.get_database",
            new=AsyncMock(return_value=mock_db),
        ),
    ):
        result = await ConversationService.mark_read("conv_missing", "auth0|user_a")

    assert result is None
    mock_db.mark_conversation_read.assert_awaited_once_with("conv_missing", "auth0|user_a", scope_partition_key=None)

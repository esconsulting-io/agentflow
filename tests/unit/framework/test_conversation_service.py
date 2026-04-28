"""Unit tests for ``framework.services.conversation_service.ConversationService``."""

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import pytest

from framework.services.conversation_service import ConversationService

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_add_system_context_part_touches_parent_when_updating_existing_part():
    db = AsyncMock()
    db.update_conversation_part.return_value = SimpleNamespace(id="ctx_1")

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result = await ConversationService.add_system_context_part(
            conversation_id="conv_1",
            content="updated context",
            part_id="ctx_1",
            extra_metadata={"source": "artifact"},
        )

    assert result.id == "ctx_1"
    db.update_conversation_part.assert_awaited_once_with(
        "ctx_1",
        {
            "content": "updated context",
            "extra_metadata": {"source": "artifact"},
            "completed_at": ANY,
        },
        touch_conversation=True,
    )
    db.create_conversation_part.assert_not_awaited()

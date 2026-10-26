from unittest.mock import AsyncMock, patch

import pytest

from framework.services.conversation_service import ConversationService

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "args"),
    [
        ("get_scoped_memory_checkpoint", ("conv_1", " bad_scope ")),
        ("get_scoped_last_response_id", ("conv_1", "", "openai", "openai/gpt-5.4")),
    ],
)
async def test_scoped_metadata_getters_validate_scope_before_read(method_name: str, args: tuple[str, ...]) -> None:
    with (
        patch.object(ConversationService, "get_conversation", new=AsyncMock()) as get_conversation,
        pytest.raises(ValueError, match="scope_key"),
    ):
        await getattr(ConversationService, method_name)(*args)

    get_conversation.assert_not_awaited()

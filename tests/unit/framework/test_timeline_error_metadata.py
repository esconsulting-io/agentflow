from datetime import datetime, timezone

import pytest

from framework.database.base import ConversationPartData
from framework.services.timeline_service import TimelineBuilder

pytestmark = [pytest.mark.unit]


def test_timeline_preserves_user_facing_provider_error_classification() -> None:
    parts = [
        ConversationPartData(
            id="msg_1",
            conversation_id="conv_error",
            part_type="user",
            seq=1,
            content="Hi",
            started_at=datetime(2026, 6, 22, 12, 0, tzinfo=timezone.utc),
        ),
        ConversationPartData(
            id="agent_error_1",
            conversation_id="conv_error",
            part_type="agent_text",
            seq=2,
            content="Your Anthropic account does not have enough credits to run this model.",
            call_id="call_1",
            root_call_id="call_1",
            started_at=datetime(2026, 6, 22, 12, 0, 1, tzinfo=timezone.utc),
            extra_metadata={
                "is_error": True,
                "error_type": "BadRequestError",
                "error_message": "Your Anthropic account does not have enough credits to run this model.",
                "error_source": "provider",
                "error_category": "provider_rate_limit",
                "retryable": True,
                "provider": "anthropic",
                "model": "anthropic/claude-sonnet-4.5",
                "retry_after_seconds": 30,
                "request_id": "req_123",
            },
        ),
    ]

    assistant = TimelineBuilder(parts, metrics=[]).build()[1]

    assert (
        assistant["metadata"]
        | {
            "error_source": "provider",
            "error_category": "provider_rate_limit",
            "retryable": True,
            "provider": "anthropic",
            "model": "anthropic/claude-sonnet-4.5",
            "retry_after_seconds": 30,
            "request_id": "req_123",
        }
        == assistant["metadata"]
    )

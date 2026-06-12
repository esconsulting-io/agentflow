from __future__ import annotations

from fastapi import HTTPException
import pytest

from app.endpoints import email_ai_drafting

pytestmark = pytest.mark.unit


def test_build_reply_threading_metadata_uses_explicit_reply_target() -> None:
    request = email_ai_drafting.DraftReplyRequest(thread_id="thread-1", reply_to_email_id="email-1")
    request.validate_contract()

    metadata = email_ai_drafting._build_reply_threading_metadata(
        request,
        [
            {
                "emailId": "email-1",
                "messageId": "provider-message-id",
                "threadId": "thread-1",
                "source": "google",
                "headers": [
                    {"name": "Message-ID", "value": "<rfc-message@example.com>"},
                    {"name": "References", "value": "<root@example.com>"},
                ],
            }
        ],
        "thread-1",
    )

    assert metadata == {
        "thread_id": "thread-1",
        "reply_to_email_id": "email-1",
        "in_reply_to": "<rfc-message@example.com>",
        "references": "<root@example.com> <rfc-message@example.com>",
    }


def test_build_reply_threading_metadata_rejects_missing_explicit_reply_target() -> None:
    request = email_ai_drafting.DraftReplyRequest(thread_id="thread-1", reply_to_email_id="email-1")
    request.validate_contract()

    with pytest.raises(HTTPException) as exc_info:
        email_ai_drafting._build_reply_threading_metadata(
            request,
            [{"emailId": "latest-email", "messageId": "provider-message-id", "threadId": "thread-1"}],
            "thread-1",
        )

    assert exc_info.value.status_code == 404

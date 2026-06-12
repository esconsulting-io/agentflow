from __future__ import annotations

import pytest

from framework.email_threading import reply_threading_from_email

pytestmark = pytest.mark.unit


def test_reply_threading_from_google_email_uses_rfc_message_id_header() -> None:
    in_reply_to, references = reply_threading_from_email(
        {
            "source": "google",
            "messageId": "provider-message-id",
            "headers": [
                {"name": "Message-ID", "value": "<rfc-message@example.com>"},
                {"name": "References", "value": "<root@example.com>"},
            ],
        }
    )

    assert in_reply_to == "<rfc-message@example.com>"
    assert references == "<root@example.com> <rfc-message@example.com>"


def test_reply_threading_from_microsoft_email_uses_provider_message_id() -> None:
    in_reply_to, references = reply_threading_from_email(
        {
            "source": "microsoft",
            "messageId": "provider-message-id",
            "headers": [{"name": "Message-ID", "value": "<rfc-message@example.com>"}],
        }
    )

    assert in_reply_to == "provider-message-id"
    assert references is None


def test_reply_threading_rejects_google_email_without_rfc_message_id() -> None:
    with pytest.raises(ValueError, match="missing an RFC Message-ID header"):
        reply_threading_from_email({"source": "google", "messageId": "provider-message-id", "headers": []})

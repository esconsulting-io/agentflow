"""Protect replacement of image loading cards across durable delivery retries."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.slack import file_delivery


async def test_image_delivery_replaces_same_placeholder_after_lost_update_ack(monkeypatch):
    @asynccontextmanager
    async def tenant(_name):
        yield

    client = type(
        "Slack",
        (),
        {
            "files_info": AsyncMock(return_value={"file": {"shares": {"private": {"C1": [{"thread_ts": "1.0"}]}}}}),
            "files_completeUploadExternal": AsyncMock(),
            "chat_update": AsyncMock(side_effect=[TimeoutError("ack lost"), {"ok": True}]),
            "chat_postMessage": AsyncMock(),
            "chat_delete": AsyncMock(),
        },
    )()
    monkeypatch.setattr(file_delivery, "tenant_context", tenant)
    integration = SimpleNamespace(
        find_user_link_by_slack_user=AsyncMock(return_value=SimpleNamespace(principal_id="user")),
        get_installation_tokens=AsyncMock(return_value=SimpleNamespace(bot_token="xoxb-test")),
    )
    monkeypatch.setattr(file_delivery, "get_slack_integration_service", lambda _bot_id: integration)
    monkeypatch.setattr(file_delivery, "AsyncWebClient", lambda **_kwargs: client)
    delivery = file_delivery.SlackResponseDelivery(
        tenant_id="tenant",
        bot_id=uuid.uuid4(),
        team_id="T1",
        channel_id="C1",
        thread_ts="1.0",
        user_id="U1",
        conversation_id="conv_test",
        principal_user_id="user",
        message_ts="2.0",
        progress_ts="2.0",
        parts=[
            file_delivery.SlackOutputPart(
                kind="text", value='Here it is: <cite url="https://example.com/source" title="Source"/>'
            ),
            file_delivery.SlackOutputPart(kind="file", value="image"),
        ],
        file_ids=["image"],
        uploads={
            "image": file_delivery.SlackUploadedFile(slack_file_id="F1", filename="image.png", content_type="image/png")
        },
    )
    payload = delivery.model_dump(mode="json")
    session = object()
    with pytest.raises(TimeoutError, match="ack lost"):
        await file_delivery.share_file(payload, session=session)
    await file_delivery.share_file(payload, session=session)
    expected = {
        "channel": "C1",
        "ts": "2.0",
        "text": "Here it is: Source\nimage.png",
        "blocks": [
            {"type": "markdown", "text": "Here it is: [Source](https://example.com/source)"},
            {"type": "image", "slack_file": {"id": "F1"}, "alt_text": "image.png"},
        ],
    }
    assert [call.kwargs for call in client.chat_update.await_args_list] == [expected, expected]
    client.chat_postMessage.assert_not_awaited()
    client.chat_delete.assert_not_awaited()
    client.files_completeUploadExternal.assert_not_awaited()

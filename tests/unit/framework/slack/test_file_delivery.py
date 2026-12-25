"""Protect replacement of image loading cards across durable delivery retries."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from slack_sdk.errors import SlackApiError

from agentflow_core.slack import file_delivery

_PLACEHOLDER_UPDATE = {
    "channel": "C1",
    "ts": "2.0",
    "text": "Here it is: Source\nimage.png",
    "blocks": [
        {"type": "markdown", "text": "Here it is: [Source](https://example.com/source)"},
        {"type": "image", "slack_file": {"id": "F1"}, "alt_text": "image.png"},
    ],
}


@pytest.fixture
def image_delivery(monkeypatch):
    """Install a Slack stub and return the payload for one image replacing its loading placeholder."""

    @asynccontextmanager
    async def tenant(_name):
        yield

    def install(client):
        monkeypatch.setattr(file_delivery, "tenant_context", tenant)
        integration = SimpleNamespace(
            find_user_link_by_slack_user=AsyncMock(return_value=SimpleNamespace(principal_id="user")),
            get_installation_tokens=AsyncMock(return_value=SimpleNamespace(bot_token="xoxb-test")),
        )
        monkeypatch.setattr(file_delivery, "get_slack_integration_service", lambda _bot_id: integration)
        monkeypatch.setattr(file_delivery, "AsyncWebClient", lambda **_kwargs: client)
        return file_delivery.SlackResponseDelivery(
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
                "image": file_delivery.SlackUploadedFile(
                    slack_file_id="F1", filename="image.png", content_type="image/png"
                )
            },
        ).model_dump(mode="json")

    return install


class _ProcessingSlack:
    """Slack finalizes a private upload, then processes it for ``processing_polls`` further files.info calls."""

    def __init__(self, processing_polls):
        self.processing_polls = processing_polls
        self.completed = False
        self.files_info_calls = 0
        self.chat_update = AsyncMock(side_effect=self._update)
        self.chat_postMessage = AsyncMock()
        self.chat_delete = AsyncMock()

    async def files_info(self, *, file):
        assert file == "F1"
        self.files_info_calls += 1
        if not self.completed:
            raise SlackApiError("Upload is not finalized", {"ok": False, "error": "file_not_found"})
        if self.processing_polls:
            self.processing_polls -= 1
            return {"file": {"id": "F1", "shares": {}}}
        return {"file": {"id": "F1", "mimetype": "image/png", "shares": {}}}

    async def files_completeUploadExternal(self, *, files):
        assert files == [{"id": "F1"}]
        self.completed = True
        return {"ok": True}

    async def _update(self, **_kwargs):
        if self.processing_polls:
            raise SlackApiError("invalid slack file", {"ok": False, "error": "invalid_blocks"})
        return {"ok": True}


async def test_image_delivery_replaces_same_placeholder_after_lost_update_ack(image_delivery):
    client = type(
        "Slack",
        (),
        {
            "files_info": AsyncMock(
                return_value={"file": {"mimetype": "image/png", "shares": {"private": {"C1": [{"thread_ts": "1.0"}]}}}}
            ),
            "files_completeUploadExternal": AsyncMock(),
            "chat_update": AsyncMock(side_effect=[TimeoutError("ack lost"), {"ok": True}]),
            "chat_postMessage": AsyncMock(),
            "chat_delete": AsyncMock(),
        },
    )()
    payload = image_delivery(client)
    session = object()
    with pytest.raises(TimeoutError, match="ack lost"):
        await file_delivery.share_file(payload, session=session)
    await file_delivery.share_file(payload, session=session)
    assert [call.kwargs for call in client.chat_update.await_args_list] == [_PLACEHOLDER_UPDATE, _PLACEHOLDER_UPDATE]
    client.chat_postMessage.assert_not_awaited()
    client.chat_delete.assert_not_awaited()
    client.files_completeUploadExternal.assert_not_awaited()


async def test_image_replaces_placeholder_on_first_attempt_once_slack_has_processed_it(image_delivery):
    client = _ProcessingSlack(processing_polls=2)
    payload = image_delivery(client)
    await file_delivery.share_file(payload, session=object())
    assert [call.kwargs for call in client.chat_update.await_args_list] == [_PLACEHOLDER_UPDATE]
    assert client.files_info_calls == 4
    client.chat_postMessage.assert_not_awaited()
    client.chat_delete.assert_not_awaited()


async def test_image_still_processing_past_the_bound_leaves_delivery_for_outbox_retry(image_delivery, monkeypatch):
    now = 0.0

    async def pass_time(seconds):
        nonlocal now
        now += seconds

    clock = SimpleNamespace(get_running_loop=lambda: SimpleNamespace(time=lambda: now), sleep=pass_time)
    monkeypatch.setattr(file_delivery, "asyncio", clock)
    client = _ProcessingSlack(processing_polls=100)
    payload = image_delivery(client)
    with pytest.raises(RuntimeError, match=r"not finished processing uploaded files \['F1'\]"):
        await file_delivery.share_file(payload, session=object())
    assert 7 < now <= 8
    client.chat_update.assert_not_awaited()
    client.chat_postMessage.assert_not_awaited()
    client.chat_delete.assert_not_awaited()
    client.processing_polls = 0
    await file_delivery.share_file(payload, session=object())
    assert [call.kwargs for call in client.chat_update.await_args_list] == [_PLACEHOLDER_UPDATE]

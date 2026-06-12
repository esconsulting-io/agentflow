from __future__ import annotations

import pytest

from framework.slack.agent_bridge import SLACK_CONVERSATION_ORIGIN_TYPE, SlackAgentBridge, build_runtime_request
from framework.slack.events import normalize_slack_event

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def test_build_runtime_request_uses_slack_turn_metadata_without_app_imports() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "Ev123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U123",
                "text": "<@UAPP> analyze this thread",
                "thread_ts": "1737677000.000001",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None

    request = build_runtime_request(turn, agent_ref="MainAgent", conversation_id="conv-slack")

    assert request.agent_ref == "MainAgent"
    assert request.message == "analyze this thread"
    assert request.message_id == turn.message_id
    assert request.conversation_id == "conv-slack"
    assert SLACK_CONVERSATION_ORIGIN_TYPE == "slack_thread"
    assert request.origin_type == SLACK_CONVERSATION_ORIGIN_TYPE
    assert request.origin_id == "slack:T123:C123:1737677000.000001"
    assert request.origin_metadata["route"] == "app_mention"
    assert request.context_refs == turn.context_refs
    assert request.session_context["slack"] == {
        "route": "app_mention",
        "team_id": "T123",
        "enterprise_id": None,
        "channel_id": "C123",
        "thread_ts": "1737677000.000001",
        "message_ts": "1737678000.123456",
        "event_ts": "1737678000.123456",
        "user_id": "U123",
        "file_ids": [],
    }
    assert request.stream is False


def test_build_runtime_request_accepts_file_only_turns() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "",
                "ts": "1737678000.123456",
                "files": [{"id": "F123"}],
            },
        }
    )
    assert turn is not None

    request = build_runtime_request(turn, attachment_ids=["attachment-1"])

    assert request.message == "Please review the attached Slack file."
    assert request.attachment_ids == ["attachment-1"]
    assert request.context_refs[-1]["ref_type"] == "file"
    assert request.context_refs[-1]["ref_id"] == "F123"
    assert request.session_context["slack"]["file_ids"] == ["F123"]


@pytest.mark.asyncio
async def test_bridge_reports_terminal_failures_with_fresh_post_message() -> None:
    class FailingRuntime:
        async def stream_turn(self, request):  # noqa: ANN001
            raise RuntimeError("boom")

    class SlackClient:
        def __init__(self) -> None:
            self.posts: list[dict] = []

        async def chat_postMessage(self, **kwargs):  # noqa: ANN003
            self.posts.append(kwargs)
            return {"ok": True}

    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "hello",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None
    client = SlackClient()

    await SlackAgentBridge(runtime_service=FailingRuntime(), slack_client=client).handle_turn(turn)

    assert client.posts == [
        {
            "channel": "D123",
            "thread_ts": "1737678000.123456",
            "text": "I hit an internal error while processing that request.",
        }
    ]

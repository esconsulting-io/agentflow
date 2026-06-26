from __future__ import annotations

import pytest

from framework.slack.assistant_surface import (
    SLACK_ASSISTANT_LOADING_MESSAGES,
    seed_assistant_thread,
    set_assistant_follow_up_prompts,
    set_assistant_thread_status,
    set_assistant_thread_title,
)
from framework.slack.events import normalize_slack_event

pytestmark = [pytest.mark.unit, pytest.mark.mock_only, pytest.mark.asyncio]


class FakeSlackClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def api_call(self, method_name: str, *, json: dict) -> dict:
        self.calls.append((method_name, json))
        return {"ok": True}


def _assistant_message_turn(text: str = "Please summarize this thread"):
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "Ev123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": text,
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None
    return turn


async def test_seeds_assistant_suggested_prompts_for_assistant_surface_routes() -> None:
    client = FakeSlackClient()
    turn = _assistant_message_turn()

    await seed_assistant_thread(client, turn)

    assert client.calls == [
        (
            "assistant.threads.setSuggestedPrompts",
            {
                "channel_id": "D123",
                "thread_ts": "1737678000.123456",
                "title": "Ask AgentFlow",
                "prompts": [
                    {
                        "title": "Find next steps",
                        "message": "What are the next steps from this Slack conversation?",
                    },
                    {
                        "title": "Draft a response",
                        "message": "Draft a concise response I can send back to this Slack conversation.",
                    },
                    {
                        "title": "Summarize context",
                        "message": ("Summarize the current Slack context and highlight anything that needs attention."),
                    },
                ],
            },
        )
    ]


async def test_sets_and_clears_assistant_status() -> None:
    client = FakeSlackClient()
    turn = _assistant_message_turn()

    await set_assistant_thread_status(
        client,
        turn,
        "is working on your request...",
        loading_messages=SLACK_ASSISTANT_LOADING_MESSAGES,
    )
    await set_assistant_thread_status(client, turn, "")

    assert client.calls == [
        (
            "assistant.threads.setStatus",
            {
                "channel_id": "D123",
                "thread_ts": "1737678000.123456",
                "status": "is working on your request...",
                "loading_messages": [
                    "Reading the Slack thread...",
                    "Checking AgentFlow context...",
                    "Drafting a response...",
                ],
            },
        ),
        (
            "assistant.threads.setStatus",
            {
                "channel_id": "D123",
                "thread_ts": "1737678000.123456",
                "status": "",
            },
        ),
    ]


async def test_sets_follow_up_prompts_after_assistant_response() -> None:
    client = FakeSlackClient()
    turn = _assistant_message_turn()

    await set_assistant_follow_up_prompts(
        client,
        turn,
        prompts=[
            {
                "title": "Draft a reply to Sarah?",
                "message": "**draft** a reply to Sarah?",
            }
        ],
    )

    assert client.calls == [
        (
            "assistant.threads.setSuggestedPrompts",
            {
                "channel_id": "D123",
                "thread_ts": "1737678000.123456",
                "title": "Recommended next prompts",
                "prompts": [
                    {
                        "title": "Draft a reply to Sarah?",
                        "message": "**draft** a reply to Sarah?",
                    },
                ],
            },
        )
    ]


async def test_skips_empty_follow_up_prompts() -> None:
    client = FakeSlackClient()
    turn = _assistant_message_turn()

    await set_assistant_follow_up_prompts(client, turn, prompts=[])

    assert client.calls == []


async def test_sets_assistant_title_from_first_user_line() -> None:
    client = FakeSlackClient()
    turn = _assistant_message_turn("  First line  \nSecond line")

    await set_assistant_thread_title(client, turn)

    assert client.calls == [
        (
            "assistant.threads.setTitle",
            {
                "channel_id": "D123",
                "thread_ts": "1737678000.123456",
                "title": "First line",
            },
        )
    ]


async def test_sets_prompt_status_and_title_for_channel_app_mentions() -> None:
    client = FakeSlackClient()
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "Ev123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U123",
                "text": "<@UAPP> hello",
                "ts": "1737678000.123456",
            },
        }
    )
    assert turn is not None

    await seed_assistant_thread(client, turn)
    await set_assistant_thread_status(
        client,
        turn,
        "is working on your request...",
        loading_messages=SLACK_ASSISTANT_LOADING_MESSAGES,
    )
    await set_assistant_thread_title(client, turn)

    assert client.calls == [
        (
            "assistant.threads.setSuggestedPrompts",
            {
                "channel_id": "C123",
                "thread_ts": "1737678000.123456",
                "title": "Ask AgentFlow",
                "prompts": [
                    {
                        "title": "Find next steps",
                        "message": "What are the next steps from this Slack conversation?",
                    },
                    {
                        "title": "Draft a response",
                        "message": "Draft a concise response I can send back to this Slack conversation.",
                    },
                    {
                        "title": "Summarize context",
                        "message": ("Summarize the current Slack context and highlight anything that needs attention."),
                    },
                ],
            },
        ),
        (
            "assistant.threads.setStatus",
            {
                "channel_id": "C123",
                "thread_ts": "1737678000.123456",
                "status": "is working on your request...",
                "loading_messages": [
                    "Reading the Slack thread...",
                    "Checking AgentFlow context...",
                    "Drafting a response...",
                ],
            },
        ),
        (
            "assistant.threads.setTitle",
            {
                "channel_id": "C123",
                "thread_ts": "1737678000.123456",
                "title": "hello",
            },
        ),
    ]

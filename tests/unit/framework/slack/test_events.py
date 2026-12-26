from __future__ import annotations

import pytest

from agentflow_core.slack.events import normalize_slack_event, slack_message_id, slack_origin_id


def test_normalizes_message_im_socket_mode_event() -> None:
    envelope = {
        "type": "events_api",
        "envelope_id": "env_1",
        "payload": {
            "team_id": "T123",
            "event_id": "Ev123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "  Can you summarize this?  ",
                "ts": "1737678000.123456",
            },
        },
    }

    turn = normalize_slack_event(envelope)

    assert turn is not None
    assert turn.route == "message.im"
    assert turn.team_id == "T123"
    assert turn.channel_id == "D123"
    assert turn.thread_ts == "1737678000.123456"
    assert turn.message_ts == "1737678000.123456"
    assert turn.user_id == "U123"
    assert turn.text == "Can you summarize this?"
    assert turn.message_id == slack_message_id(
        team_id="T123",
        channel_id="D123",
        message_ts="1737678000.123456",
    )
    assert turn.origin_id == slack_origin_id(team_id="T123", channel_id="D123", thread_ts="1737678000.123456")
    assert turn.origin_metadata["route"] == "message.im"
    assert turn.context_refs == [
        {
            "ref_system": "slack_thread",
            "ref_type": "thread",
            "ref_id": "T123:D123:1737678000.123456",
            "label": "Slack thread",
            "metadata": {
                "team_id": "T123",
                "conversation_id": "D123",
                "conversation_type": "direct_message",
                "thread_ts": "1737678000.123456",
                "message_ts": "1737678000.123456",
            },
        }
    ]


def test_normalizes_app_mention_and_strips_leading_bot_mentions() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U234",
                "text": "<@UAPP> <@UOTHER> help with the account plan",
                "thread_ts": "1737677999.000001",
                "ts": "1737678000.123456",
            },
        }
    )

    assert turn is not None
    assert turn.route == "app_mention"
    assert turn.channel_id == "C123"
    assert turn.thread_ts == "1737677999.000001"
    assert turn.message_ts == "1737678000.123456"
    assert turn.text == "help with the account plan"
    assert turn.context_refs[0]["ref_id"] == "T123:C123:1737677999.000001"
    assert turn.context_refs[0]["metadata"]["conversation_type"] == "public_channel"


def test_app_mention_parser_handles_many_mentions_without_regex_backtracking() -> None:
    mentions = " ".join(f"<@U{index}>" for index in range(2_000))
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U234",
                "text": f"{mentions} summarize this",
                "ts": "1737678000.123456",
            },
        }
    )

    assert turn is not None
    assert turn.text == "summarize this"


def test_app_mention_parser_leaves_malformed_leading_mention_unchanged() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U234",
                "text": "<@UAPP summarize this",
                "ts": "1737678000.123456",
            },
        }
    )

    assert turn is not None
    assert turn.text == "<@UAPP summarize this"


def test_normalizes_message_file_ids() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "app_mention",
                "channel": "C123",
                "user": "U234",
                "text": "<@UAPP> review this",
                "thread_ts": "1737677999.000001",
                "ts": "1737678000.123456",
                "files": [{"id": "F123"}, {"id": "F456"}, {"id": "F123"}],
            },
        }
    )

    assert turn is not None
    assert turn.file_ids == ("F123", "F456")
    assert turn.origin_metadata["file_ids"] == ["F123", "F456"]


def test_ignores_bare_file_shared_event() -> None:
    assert (
        normalize_slack_event(
            {
                "team_id": "T123",
                "event_id": "Ev-file",
                "event": {
                    "type": "file_shared",
                    "channel_id": "C123",
                    "user_id": "U234",
                    "file_id": "F123",
                    "event_ts": "1737678000.123456",
                },
            }
        )
        is None
    )


@pytest.mark.parametrize(
    ("event_type", "route"),
    [
        ("assistant_thread_started", "assistant_thread_started"),
        ("assistant_thread_context_changed", "assistant_thread_context_changed"),
    ],
)
def test_normalizes_assistant_thread_events(event_type: str, route: str) -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event_id": "Ev-assistant",
            "event": {
                "type": event_type,
                "assistant_thread": {
                    "channel_id": "D123",
                    "thread_ts": "1737678000.123456",
                    "context": {
                        "channel_id": "C999",
                        "team_id": "T123",
                        "enterprise_id": "E123",
                    },
                },
                "event_ts": "1737678001.000000",
                "user_id": "U123",
            },
        }
    )

    assert turn is not None
    assert turn.route == route
    assert turn.channel_id == "D123"
    assert turn.thread_ts == "1737678000.123456"
    assert turn.message_ts == "1737678000.123456"
    assert turn.event_ts == "1737678001.000000"
    assert turn.user_id == "U123"
    assert turn.text == ""
    assert turn.origin_id == "slack:T123:D123:1737678000.123456"
    assert turn.context_refs[0]["ref_id"] == "T123:D123:1737678000.123456"
    assert turn.assistant_context is None
    assert turn.assistant_context_candidate is not None
    assert turn.assistant_context_candidate.channel_id == "C999"
    assert turn.assistant_context_candidate.to_metadata() == {
        "channel_id": "C999",
        "team_id": "T123",
        "enterprise_id": "E123",
    }
    assert "assistant_context" not in turn.origin_metadata


def test_ignores_assistant_context_with_mismatched_team() -> None:
    turn = normalize_slack_event(
        {
            "team_id": "T123",
            "event": {
                "type": "assistant_thread_context_changed",
                "assistant_thread": {
                    "channel_id": "D123",
                    "thread_ts": "1737678000.123456",
                    "context": {"channel_id": "C999", "team_id": "T999"},
                },
                "event_ts": "1737678001.000000",
                "user_id": "U123",
            },
        }
    )

    assert turn is not None
    assert turn.assistant_context is None
    assert turn.assistant_context_candidate is None
    assert "assistant_context" not in turn.origin_metadata


def test_generates_deterministic_ids_for_same_slack_event() -> None:
    envelope = {
        "payload": {
            "team_id": "T123",
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": "D123",
                "user": "U123",
                "text": "hello",
                "thread_ts": "1737677000.000001",
                "ts": "1737678000.123456",
            },
        }
    }

    first = normalize_slack_event(envelope)
    second = normalize_slack_event(dict(envelope))

    assert first is not None
    assert second is not None
    assert first.message_id == second.message_id
    assert first.origin_id == second.origin_id
    assert first.message_id == "slack_msg_70d65d026fdf17c18d4039bfc374fd18"
    assert first.origin_id == "slack:T123:D123:1737677000.000001"


def test_ignores_bot_message_events() -> None:
    assert (
        normalize_slack_event(
            {
                "team_id": "T123",
                "event": {
                    "type": "message",
                    "channel_type": "im",
                    "channel": "D123",
                    "bot_id": "B123",
                    "text": "ignore me",
                    "ts": "1737678000.123456",
                },
            }
        )
        is None
    )


def test_ignores_bot_authored_app_mention() -> None:
    assert (
        normalize_slack_event(
            {
                "team_id": "T123",
                "event": {
                    "type": "app_mention",
                    "channel": "C123",
                    "user": "U234",
                    "bot_id": "B123",
                    "text": "<@UAPP> echo loop",
                    "thread_ts": "1737677999.000001",
                    "ts": "1737678000.123456",
                },
            }
        )
        is None
    )


def test_ignores_events_without_slack_team_identity() -> None:
    assert (
        normalize_slack_event(
            {
                "event_id": "Ev123",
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
        is None
    )


@pytest.mark.parametrize("channel_type", ["channel", "group", "mpim"])
def test_normalizes_human_thread_replies_but_not_unaddressed_channel_messages(channel_type):
    event = {
        "type": "message",
        "channel_type": channel_type,
        "channel": "C123",
        "user": "U123",
        "ts": "1700000001.000001",
        "text": "continue",
    }
    assert normalize_slack_event({"team_id": "T123", "event": event}) is None
    event["thread_ts"] = "1700000000.000001"
    reply = normalize_slack_event({"team_id": "T123", "event": event})
    assert reply.route == "message.thread"
    assert reply.thread_ts == "1700000000.000001"
    assert reply.text == "continue"
    assert reply.origin_metadata["channel_type"] == (
        "public_channel" if channel_type == "channel" else "private_channel"
    )
    event["subtype"] = "channel_topic"
    assert normalize_slack_event({"team_id": "T123", "event": event}) is None
    event.pop("subtype")
    event["bot_id"] = "B123"
    if channel_type == "mpim":
        assert normalize_slack_event({"team_id": "T123", "event": event}) is None
        return
    assert normalize_slack_event({"team_id": "T123", "event": event}).route == "message.thread"
    event["metadata"] = {"event_type": "agentflow_notice"}
    assert normalize_slack_event({"team_id": "T123", "event": event}) is None

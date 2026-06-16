from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from typing import Any

REGENERATE_ACTION_ID = "slack_regenerate"
_REGENERATE_VALUE_MAX_LENGTH = 2000

INTERRUPTED_NOTICE_TEXT = "⚠️ This response was interrupted and may be incomplete."
REGENERATE_BUTTON_TEXT = "🔄 Regenerate"
REGENERATING_NOTICE_TEXT = "🔄 Regenerating…"
REGENERATE_ALREADY_UPDATED_TEXT = "Couldn't regenerate — this thread was already updated."


@dataclass(frozen=True)
class SlackRegenerateRequest:
    """Embedded regenerate target carried in the Regenerate button value."""

    team_id: str
    channel_id: str
    thread_ts: str
    user_part_id: str


@dataclass(frozen=True)
class SlackRegenerateAction:
    """Normalized ``block_actions`` payload for the Regenerate button."""

    target: SlackRegenerateRequest
    clicked_by_user_id: str | None
    notice_message_ts: str | None
    notice_channel_id: str


def encode_regenerate_value(target: SlackRegenerateRequest) -> str:
    """Encode a regenerate target into a compact JSON button value (Slack caps at 2000 chars)."""
    value = json.dumps(
        {
            "t": target.team_id,
            "c": target.channel_id,
            "h": target.thread_ts,
            "u": target.user_part_id,
        },
        separators=(",", ":"),
    )
    if len(value) > _REGENERATE_VALUE_MAX_LENGTH:
        raise ValueError("Slack regenerate button value exceeds the 2000-character limit")
    return value


def build_interrupted_notice_blocks(target: SlackRegenerateRequest) -> list[dict[str, Any]]:
    """Build the interrupted-notice context block plus a Regenerate action button."""
    return [
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": INTERRUPTED_NOTICE_TEXT}],
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": REGENERATE_BUTTON_TEXT, "emoji": True},
                    "action_id": REGENERATE_ACTION_ID,
                    "value": encode_regenerate_value(target),
                }
            ],
        },
    ]


def build_regenerating_notice_blocks(text: str = REGENERATING_NOTICE_TEXT) -> list[dict[str, Any]]:
    """Build a button-less context block shown after the Regenerate button is clicked."""
    return [
        {
            "type": "context",
            "elements": [{"type": "mrkdwn", "text": text}],
        }
    ]


def decode_regenerate_value(value: str) -> SlackRegenerateRequest:
    """Decode a Regenerate button value, rejecting malformed or incomplete payloads."""
    payload = json.loads(value)
    if not isinstance(payload, Mapping):
        raise ValueError("Slack regenerate value must be a JSON object")
    team_id = _required_str(payload.get("t"), "team_id")
    channel_id = _required_str(payload.get("c"), "channel_id")
    thread_ts = _required_str(payload.get("h"), "thread_ts")
    user_part_id = _required_str(payload.get("u"), "user_part_id")
    return SlackRegenerateRequest(
        team_id=team_id,
        channel_id=channel_id,
        thread_ts=thread_ts,
        user_part_id=user_part_id,
    )


def normalize_regenerate_action(payload: Mapping[str, Any]) -> SlackRegenerateAction | None:
    """Normalize a Slack ``block_actions`` payload into a regenerate action.

    Returns ``None`` when the payload is not a Regenerate button click.
    """
    if not isinstance(payload, Mapping):
        return None
    if payload.get("type") != "block_actions":
        return None
    action = _regenerate_action(payload.get("actions"))
    if action is None:
        return None
    value = action.get("value")
    if not isinstance(value, str) or not value:
        return None
    try:
        target = decode_regenerate_value(value)
    except ValueError:
        return None

    user = payload.get("user")
    clicked_by_user_id = user.get("id") if isinstance(user, Mapping) else None
    message = payload.get("message")
    notice_message_ts = message.get("ts") if isinstance(message, Mapping) else None
    notice_channel_id = _action_channel_id(payload) or target.channel_id
    return SlackRegenerateAction(
        target=target,
        clicked_by_user_id=clicked_by_user_id if isinstance(clicked_by_user_id, str) else None,
        notice_message_ts=notice_message_ts if isinstance(notice_message_ts, str) else None,
        notice_channel_id=notice_channel_id,
    )


def _regenerate_action(actions: Any) -> Mapping[str, Any] | None:
    if not isinstance(actions, list):
        return None
    for action in actions:
        if isinstance(action, Mapping) and action.get("action_id") == REGENERATE_ACTION_ID:
            return action
    return None


def _action_channel_id(payload: Mapping[str, Any]) -> str | None:
    channel = payload.get("channel")
    if isinstance(channel, Mapping):
        channel_id = channel.get("id")
        if isinstance(channel_id, str) and channel_id:
            return channel_id
    container = payload.get("container")
    if isinstance(container, Mapping):
        channel_id = container.get("channel_id")
        if isinstance(channel_id, str) and channel_id:
            return channel_id
    return None


def _required_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"Slack regenerate value field {field_name} must be a non-empty string")
    return value

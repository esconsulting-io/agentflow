from __future__ import annotations

import pytest

from framework.slack.interactive import (
    SlackRegenerateRequest,
    decode_regenerate_value,
    encode_regenerate_value,
    normalize_regenerate_action,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _block_actions_payload(value: str) -> dict:
    return {
        "type": "block_actions",
        "user": {"id": "U999"},
        "channel": {"id": "C123"},
        "message": {"ts": "1737690000.000100"},
        "container": {"channel_id": "C123", "message_ts": "1737690000.000100"},
        "actions": [
            {
                "action_id": "slack_regenerate",
                "type": "button",
                "value": value,
            }
        ],
    }


def test_encode_decode_round_trips_regenerate_target() -> None:
    target = SlackRegenerateRequest(
        team_id="T123",
        channel_id="C123",
        thread_ts="1737677000.000001",
        user_part_id="slack_msg_abc123",
    )
    value = encode_regenerate_value(target)
    assert len(value) < 2000
    assert decode_regenerate_value(value) == target


def test_encode_rejects_oversized_value() -> None:
    target = SlackRegenerateRequest(
        team_id="T" * 2100,
        channel_id="C123",
        thread_ts="1737677000.000001",
        user_part_id="slack_msg_abc123",
    )
    with pytest.raises(ValueError, match="2000-character"):
        encode_regenerate_value(target)


def test_normalize_regenerate_action_extracts_target_and_click_context() -> None:
    target = SlackRegenerateRequest(
        team_id="T123",
        channel_id="C123",
        thread_ts="1737677000.000001",
        user_part_id="slack_msg_abc123",
    )
    payload = _block_actions_payload(encode_regenerate_value(target))

    action = normalize_regenerate_action(payload)

    assert action is not None
    assert action.target == target
    assert action.clicked_by_user_id == "U999"
    assert action.notice_message_ts == "1737690000.000100"
    assert action.notice_channel_id == "C123"


def test_normalize_regenerate_action_ignores_other_actions() -> None:
    payload = _block_actions_payload("{}")
    payload["actions"][0]["action_id"] = "some_other_button"
    assert normalize_regenerate_action(payload) is None


def test_normalize_regenerate_action_ignores_non_block_actions() -> None:
    assert normalize_regenerate_action({"type": "view_submission"}) is None


def test_decode_rejects_incomplete_value() -> None:
    with pytest.raises(ValueError, match="user_part_id"):
        decode_regenerate_value('{"t":"T1","c":"C1","h":"1.1"}')


@pytest.mark.parametrize(
    "value",
    [
        "not-json",
        '{"t":"T1","c":"C1"',
        '{"t":"T1","c":"C1","h":"1.1"}',
        '{"t":1,"c":"C1","h":"1.1","u":"U1"}',
        "[]",
    ],
)
def test_normalize_regenerate_action_ignores_malformed_value(value: str) -> None:
    assert normalize_regenerate_action(_block_actions_payload(value)) is None

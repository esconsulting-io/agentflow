from __future__ import annotations

import json

import pytest

from config.settings import settings
from framework.slack.block_kit import (
    could_be_slack_block_kit_payload_prefix,
    parse_slack_block_kit_payload,
    render_slack_response,
    should_buffer_slack_block_kit_payload_prefix,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _payload() -> dict:
    return {
        "text": "Weekly status",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": "Weekly status"}},
            {"type": "section", "text": {"type": "mrkdwn", "text": "*Green* across the board"}},
        ],
    }


def test_render_slack_response_extracts_explicit_fenced_block_kit() -> None:
    rendered = render_slack_response(
        f"Here is the status:\n\n```slack-block-kit\n{json.dumps(_payload())}\n```\n\nDone."
    )

    assert rendered.markdown_text == "Here is the status:\n\nDone."
    assert rendered.fallback_text == "Weekly status"
    assert rendered.blocks == _payload()["blocks"]


def test_render_slack_response_renders_pure_json_block_kit_payload() -> None:
    rendered = render_slack_response(json.dumps(_payload()))

    assert rendered.markdown_text == ""
    assert rendered.blocks == _payload()["blocks"]


def test_render_slack_response_keeps_mixed_json_code_examples_as_markdown() -> None:
    text = f"Here is an example:\n\n```json\n{json.dumps(_payload())}\n```"

    rendered = render_slack_response(text)

    assert rendered.markdown_text == text
    assert rendered.blocks is None


def test_parse_slack_block_kit_payload_rejects_unwired_interactive_blocks() -> None:
    payload = {
        "text": "Approve?",
        "blocks": [
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Approve"},
                        "action_id": "approve",
                    }
                ],
            }
        ],
    }

    assert parse_slack_block_kit_payload(json.dumps(payload)) is None


def test_parse_slack_block_kit_payload_rejects_interactive_accessories() -> None:
    payload = {
        "text": "Approve?",
        "blocks": [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "Approve this?"},
                "accessory": {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Approve"},
                    "action_id": "approve",
                },
            }
        ],
    }

    assert parse_slack_block_kit_payload(json.dumps(payload)) is None


def test_parse_slack_block_kit_payload_applies_broad_mention_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SLACK_BROAD_MENTION_POLICY", "block")
    payload = {
        "text": "Ping <!here>",
        "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": "Ping <!channel>"}}],
    }

    parsed = parse_slack_block_kit_payload(json.dumps(payload))

    assert parsed is not None
    assert parsed.fallback_text == "Ping &lt;!here&gt;"
    assert parsed.blocks[0]["text"]["text"] == "Ping &lt;!channel&gt;"


def test_block_kit_prefix_detection_is_narrow() -> None:
    assert could_be_slack_block_kit_payload_prefix("```slack-block-kit\n{") is True
    assert could_be_slack_block_kit_payload_prefix("```python") is False
    assert could_be_slack_block_kit_payload_prefix("{") is True
    assert could_be_slack_block_kit_payload_prefix("Here is regular prose") is False


def test_block_kit_stream_buffering_bounds_ambiguous_json_prefixes() -> None:
    assert should_buffer_slack_block_kit_payload_prefix("{") is True
    assert should_buffer_slack_block_kit_payload_prefix('{"analysis":"' + ("x" * 410)) is False
    assert should_buffer_slack_block_kit_payload_prefix("```python\nprint('hi')") is False
    assert should_buffer_slack_block_kit_payload_prefix("```slack-block-kit\n" + (" " * 800)) is True

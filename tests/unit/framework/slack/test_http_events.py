from __future__ import annotations

import hashlib
import hmac
import json
from urllib.parse import urlencode

import pytest

from framework.slack.http_events import (
    SlackHttpRequestError,
    event_callback_id,
    event_callback_team_id,
    interactivity_team_id,
    parse_slack_interactivity_body,
    parse_slack_json_body,
    verify_slack_http_signature,
)

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


def _signature(secret: str, timestamp: str, body: bytes) -> str:
    base = b"v0:" + timestamp.encode("utf-8") + b":" + body
    return "v0=" + hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()


def test_verifies_slack_http_signature_over_exact_body() -> None:
    body = b'{"type":"event_callback"}'
    timestamp = "1700000000"

    verify_slack_http_signature(
        signing_secret="secret",
        timestamp=timestamp,
        signature=_signature("secret", timestamp, body),
        body=body,
        now_seconds=1700000001,
    )


def test_rejects_invalid_slack_http_signature() -> None:
    with pytest.raises(SlackHttpRequestError, match="signature is invalid"):
        verify_slack_http_signature(
            signing_secret="secret",
            timestamp="1700000000",
            signature="v0=bad",
            body=b"{}",
            now_seconds=1700000000,
        )


def test_rejects_stale_slack_http_timestamp() -> None:
    body = b"{}"
    timestamp = "1700000000"

    with pytest.raises(SlackHttpRequestError, match="replay window"):
        verify_slack_http_signature(
            signing_secret="secret",
            timestamp=timestamp,
            signature=_signature("secret", timestamp, body),
            body=body,
            now_seconds=1700000601,
        )


def test_parses_slack_json_body_as_object() -> None:
    assert parse_slack_json_body(b'{"type":"url_verification","challenge":"abc"}') == {
        "type": "url_verification",
        "challenge": "abc",
    }

    with pytest.raises(SlackHttpRequestError, match="JSON object"):
        parse_slack_json_body(b'["not", "object"]')


def test_parses_slack_interactivity_body_exact_payload_field() -> None:
    payload = {"type": "block_actions", "team": {"id": "T123"}}
    body = urlencode({"payload": json.dumps(payload)}).encode("utf-8")

    assert parse_slack_interactivity_body(body) == payload

    with pytest.raises(SlackHttpRequestError, match="exactly one payload"):
        parse_slack_interactivity_body(b"payload=%7B%7D&payload=%7B%7D")


def test_extracts_documented_slack_team_and_event_ids() -> None:
    event_payload = {"team_id": "T123", "event_id": "Ev123"}
    action_payload = {"team": {"id": "T123"}}

    assert event_callback_team_id(event_payload) == "T123"
    assert event_callback_id(event_payload) == "Ev123"
    assert interactivity_team_id(action_payload) == "T123"
    assert event_callback_team_id({"team": {"id": "T123"}}) is None
    assert interactivity_team_id({"team_id": "T123"}) is None

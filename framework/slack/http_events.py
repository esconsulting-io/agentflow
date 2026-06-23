from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import parse_qs


class SlackHttpRequestError(ValueError):
    """Raised when an inbound Slack HTTP request fails boundary validation."""


def verify_slack_http_signature(
    *,
    signing_secret: str | None,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    now_seconds: int | None = None,
    max_age_seconds: int = 300,
) -> None:
    """Verify Slack's v0 request signature over the exact raw body bytes."""
    secret = _required_non_empty(signing_secret, "SLACK_SIGNING_SECRET")
    request_timestamp = _parse_timestamp(timestamp)
    current_time = int(time.time()) if now_seconds is None else now_seconds
    if abs(current_time - request_timestamp) > max_age_seconds:
        raise SlackHttpRequestError("Slack request timestamp is outside the accepted replay window.")

    expected = (
        "v0="
        + hmac.new(
            secret.encode("utf-8"),
            b"v0:" + str(request_timestamp).encode("utf-8") + b":" + body,
            hashlib.sha256,
        ).hexdigest()
    )
    if not isinstance(signature, str) or not hmac.compare_digest(expected, signature):
        raise SlackHttpRequestError("Slack request signature is invalid.")


def parse_slack_json_body(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SlackHttpRequestError("Slack request body must be a JSON object.") from exc
    if not isinstance(payload, dict):
        raise SlackHttpRequestError("Slack request body must be a JSON object.")
    return payload


def parse_slack_interactivity_body(body: bytes) -> dict[str, Any]:
    try:
        form = parse_qs(body.decode("utf-8"), keep_blank_values=False, strict_parsing=True)
    except (UnicodeDecodeError, ValueError) as exc:
        raise SlackHttpRequestError("Slack interactivity body must be form-encoded.") from exc
    payload_values = form.get("payload")
    if payload_values is None or len(payload_values) != 1:
        raise SlackHttpRequestError("Slack interactivity body must include exactly one payload field.")
    try:
        payload = json.loads(payload_values[0])
    except json.JSONDecodeError as exc:
        raise SlackHttpRequestError("Slack interactivity payload must be a JSON object.") from exc
    if not isinstance(payload, dict):
        raise SlackHttpRequestError("Slack interactivity payload must be a JSON object.")
    return payload


def event_callback_team_id(payload: Mapping[str, Any]) -> str | None:
    """Return the Slack workspace id from a documented Events API callback."""
    value = payload.get("team_id")
    return value if isinstance(value, str) and value else None


def interactivity_team_id(payload: Mapping[str, Any]) -> str | None:
    """Return the Slack workspace id from a documented block_actions payload."""
    team = payload.get("team")
    if not isinstance(team, Mapping):
        return None
    value = team.get("id")
    return value if isinstance(value, str) and value else None


def event_callback_id(payload: Mapping[str, Any]) -> str | None:
    value = payload.get("event_id")
    return value if isinstance(value, str) and value else None


def event_callback_type(payload: Mapping[str, Any]) -> str | None:
    event = payload.get("event")
    if not isinstance(event, Mapping):
        return None
    value = event.get("type")
    return value if isinstance(value, str) and value else None


def _required_non_empty(value: str | None, field_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise SlackHttpRequestError(f"{field_name} must be configured.")
    return value


def _parse_timestamp(value: str | None) -> int:
    if not isinstance(value, str) or not value:
        raise SlackHttpRequestError("Slack request timestamp is required.")
    try:
        return int(value)
    except ValueError as exc:
        raise SlackHttpRequestError("Slack request timestamp must be an integer.") from exc

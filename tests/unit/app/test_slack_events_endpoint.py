from __future__ import annotations

import hashlib
import hmac
import json
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest

from agentflow_core.app.endpoints import slack_events
from agentflow_core.app.endpoints.slack_events import router
from agentflow_core.config.settings import settings


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return TestClient(app)


def _signed_headers(secret: str, body: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    signature = (
        "v0="
        + hmac.new(
            secret.encode("utf-8"),
            b"v0:" + timestamp.encode("utf-8") + b":" + body,
            hashlib.sha256,
        ).hexdigest()
    )
    return {
        "content-type": "application/json",
        "x-slack-request-timestamp": timestamp,
        "x-slack-signature": signature,
    }


def test_slack_events_endpoint_answers_url_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "test-secret"
    monkeypatch.setattr(settings, "SLACK_SIGNING_SECRET", SecretStr(secret))
    body = json.dumps({"type": "url_verification", "challenge": "challenge-1"}, separators=(",", ":")).encode()

    response = _client().post("/api/v1/slack/events", content=body, headers=_signed_headers(secret, body))

    assert response.status_code == 200
    assert response.json() == {"challenge": "challenge-1"}


def test_slack_events_endpoint_dispatches_signed_event_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "test-secret"
    dispatched: list[dict] = []

    class FakeDispatcher:
        async def enqueue_event_callback(self, payload: dict) -> None:
            dispatched.append(payload)

    monkeypatch.setattr(settings, "SLACK_SIGNING_SECRET", SecretStr(secret))
    monkeypatch.setattr(slack_events, "get_slack_http_dispatcher", lambda _bot_id=None: FakeDispatcher())
    payload = {
        "type": "event_callback",
        "team_id": "T123",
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
    body = json.dumps(payload, separators=(",", ":")).encode()

    response = _client().post("/api/v1/slack/events", content=body, headers=_signed_headers(secret, body))

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert dispatched == [payload]


def test_tenant_slack_events_endpoint_uses_tenant_signing_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "tenant-secret"
    dispatched: list[tuple[dict, str | None]] = []

    class FakeSlackService:
        async def get_app_signing_secret(self, *, tenant_id: str) -> str:
            assert tenant_id == "tenant_a"
            return secret

    class FakeDispatcher:
        async def enqueue_event_callback(self, payload: dict, tenant_id: str | None = None) -> None:
            dispatched.append((payload, tenant_id))

    monkeypatch.setattr(slack_events, "get_slack_integration_service", lambda _bot_id=None: FakeSlackService())
    monkeypatch.setattr(slack_events, "get_slack_http_dispatcher", lambda _bot_id=None: FakeDispatcher())
    payload = {
        "type": "event_callback",
        "team_id": "T123",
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
    body = json.dumps(payload, separators=(",", ":")).encode()

    response = _client().post(
        "/api/v1/slack/tenants/tenant_a/events",
        content=body,
        headers=_signed_headers(secret, body),
    )

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert dispatched == [(payload, "tenant_a")]


def test_slack_events_endpoint_rejects_bad_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SLACK_SIGNING_SECRET", SecretStr("test-secret"))
    body = b'{"type":"event_callback"}'

    response = _client().post(
        "/api/v1/slack/events",
        content=body,
        headers={
            "content-type": "application/json",
            "x-slack-request-timestamp": str(int(time.time())),
            "x-slack-signature": "v0=bad",
        },
    )

    assert response.status_code == 401


def test_slack_events_endpoint_reports_missing_signing_secret_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "SLACK_SIGNING_SECRET", None)
    body = b'{"type":"event_callback"}'

    response = _client().post(
        "/api/v1/slack/events",
        content=body,
        headers={
            "content-type": "application/json",
            "x-slack-request-timestamp": str(int(time.time())),
            "x-slack-signature": "v0=bad",
        },
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "Slack integration not available."}


def test_signed_slash_command_queues_bound_agent_without_persisting_callback_capabilities(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from urllib.parse import urlencode
    from uuid import uuid4

    bot_id = uuid4()
    queued = AsyncMock()
    service = SimpleNamespace(
        get_app_signing_secret=AsyncMock(return_value="test-secret"),
        require_bot=AsyncMock(return_value=SimpleNamespace(commands=["/assistant"])),
        require_enabled_installation=AsyncMock(return_value=SimpleNamespace(app_id="A123")),
    )
    monkeypatch.setattr(
        slack_events, "get_slack_integration_service", lambda selected: service if selected == bot_id else None
    )
    monkeypatch.setattr(slack_events, "queue_slack_turn", queued)
    fields = {
        "api_app_id": "A123",
        "team_id": "T123",
        "channel_id": "C123",
        "channel_name": "sales",
        "user_id": "U123",
        "command": "/assistant",
        "text": "hello",
        "trigger_id": "trigger-123",
        "response_url": "https://hooks.slack.com/commands/private-capability",
        "token": "deprecated-secret",
    }
    body = urlencode(fields).encode()
    headers = _signed_headers("test-secret", body)
    headers["content-type"] = "application/x-www-form-urlencoded"
    url = f"/api/v1/slack/tenants/tenant_a/commands?bot_id={bot_id}"
    response = _client().post(url, content=body, headers=headers)
    assert response.status_code == 200
    assert response.json() == {"response_type": "ephemeral", "text": "Your request has been queued."}
    accepted = queued.call_args.kwargs["request"]
    assert accepted.bot_id == bot_id
    assert accepted.kind == "command"
    assert accepted.payload["text"] == "hello"
    assert accepted.payload["channel_name"] == "sales"
    assert set(accepted.payload) == {
        "api_app_id",
        "team_id",
        "channel_id",
        "channel_name",
        "user_id",
        "command",
        "text",
        "invocation_id",
    }
    first_identity = accepted.payload["invocation_id"]
    assert _client().post(url, content=body, headers=headers).status_code == 200
    assert queued.call_args.kwargs["request"].payload["invocation_id"] == first_identity
    service.require_enabled_installation.return_value.app_id = "A999"
    queued.reset_mock()
    assert _client().post(url, content=body, headers=headers).status_code == 403
    queued.assert_not_awaited()
    headers["x-slack-signature"] = "v0=invalid"
    assert _client().post(url, content=body, headers=headers).status_code == 401
    queued.assert_not_awaited()


@pytest.mark.parametrize("signed", [True, False])
def test_tenant_bot_event_url_verification_requires_its_saved_signing_secret(monkeypatch, signed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from uuid import uuid4

    bot_id = uuid4()
    get_secret = AsyncMock(return_value="saved-bot-signing-secret")
    dispatcher = Mock()

    def service(selected):
        assert selected == bot_id
        return SimpleNamespace(get_app_signing_secret=get_secret)

    monkeypatch.setattr(slack_events, "get_slack_integration_service", service)
    monkeypatch.setattr(slack_events, "get_slack_http_dispatcher", dispatcher)
    body = json.dumps({"type": "url_verification", "challenge": "verify-this-bot"}, separators=(",", ":")).encode()
    headers = _signed_headers("saved-bot-signing-secret" if signed else "different-app-secret", body)
    response = _client().post(f"/api/v1/slack/tenants/tenant_a/events?bot_id={bot_id}", content=body, headers=headers)
    assert response.status_code == (200 if signed else 401)
    assert response.json() == (
        {"challenge": "verify-this-bot"} if signed else {"detail": "Slack request verification failed."}
    )
    get_secret.assert_awaited_once_with(tenant_id="tenant_a")
    dispatcher.assert_not_called()

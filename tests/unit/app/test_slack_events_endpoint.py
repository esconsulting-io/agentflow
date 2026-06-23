from __future__ import annotations

import hashlib
import hmac
import json
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import slack_events
from app.endpoints.slack_events import router
from config.settings import settings

pytestmark = [pytest.mark.unit, pytest.mark.mock_only]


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
    monkeypatch.setattr(settings, "SLACK_SIGNING_SECRET", secret)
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

    monkeypatch.setattr(settings, "SLACK_SIGNING_SECRET", secret)
    monkeypatch.setattr(slack_events, "get_slack_http_dispatcher", lambda: FakeDispatcher())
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

    monkeypatch.setattr(slack_events, "get_slack_integration_service", lambda: FakeSlackService())
    monkeypatch.setattr(slack_events, "get_slack_http_dispatcher", lambda: FakeDispatcher())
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
    monkeypatch.setattr(settings, "SLACK_SIGNING_SECRET", "test-secret")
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

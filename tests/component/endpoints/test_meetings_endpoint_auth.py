from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import meetings
from framework.middleware.auth0_middleware import Auth0User


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(meetings.router)
    return app


async def _machine_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="service-user",
        email="service-user",
        tenant_name="tenant-a",
        name="syncly-api",
        principal_type="machine",
        auth0_client_id="syncly-api-client",
        token_subject="syncly-api-client@clients",
    )


async def _user_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
        email="user@example.com",
        tenant_name="tenant-a",
        name="Example User",
        principal_type="user",
    )


def test_summarize_transcript_rejects_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[meetings.get_current_principal] = _machine_principal
    client = TestClient(app)

    summarize_mock = AsyncMock(return_value={"summary": "ok", "action_items": [], "risks": []})
    monkeypatch.setattr("tools.meetings.transcript_summary.summarize_transcript", summarize_mock)

    response = client.post(
        "/api/meetings/summarize-transcript",
        json={"meeting_id": "meeting-123", "force": False},
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "This endpoint requires a user principal."}
    summarize_mock.assert_not_awaited()


def test_summarize_transcript_allows_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[meetings.get_current_principal] = _user_principal
    client = TestClient(app)

    summarize_mock = AsyncMock(return_value={"summary": "ok", "action_items": [], "risks": []})
    monkeypatch.setattr("tools.meetings.transcript_summary.summarize_transcript", summarize_mock)

    response = client.post(
        "/api/meetings/summarize-transcript",
        json={"meeting_id": "meeting-123", "force": False},
    )

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["summary"] == "ok"
    summarize_mock.assert_awaited_once_with("meeting-123", force=False)

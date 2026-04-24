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
    monkeypatch.setattr(meetings, "summarize_transcript", summarize_mock)

    response = client.post(
        "/meetings/summarize-transcript",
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
    monkeypatch.setattr(meetings, "summarize_transcript", summarize_mock)

    response = client.post(
        "/meetings/summarize-transcript",
        json={"meeting_id": "meeting-123", "force": False},
    )

    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["summary"] == "ok"
    summarize_mock.assert_awaited_once_with("meeting-123", force=False, linked_accounts_context=None)


def test_summarize_transcript_forwards_linked_accounts_context(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[meetings.get_current_principal] = _user_principal
    client = TestClient(app)

    linked_accounts_context = {"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]}
    summarize_mock = AsyncMock(return_value={"summary": "ok", "action_items": [], "risks": []})
    monkeypatch.setattr(meetings, "summarize_transcript", summarize_mock)

    response = client.post(
        "/meetings/summarize-transcript",
        json={
            "meeting_id": "meeting-123",
            "force": True,
            "linked_accounts_context": linked_accounts_context,
        },
    )

    assert response.status_code == 200
    summarize_mock.assert_awaited_once_with(
        "meeting-123",
        force=True,
        linked_accounts_context=linked_accounts_context,
    )


def test_summarize_transcript_maps_missing_meeting_to_404(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[meetings.get_current_principal] = _user_principal
    client = TestClient(app)

    summarize_mock = AsyncMock(side_effect=meetings.TranscriptNotFoundError("not found"))
    monkeypatch.setattr(meetings, "summarize_transcript", summarize_mock)

    response = client.post(
        "/meetings/summarize-transcript",
        json={"meeting_id": "meeting-404", "force": False},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Meeting not found."}
    summarize_mock.assert_awaited_once_with("meeting-404", force=False, linked_accounts_context=None)


def test_summarize_transcript_maps_missing_transcript_to_404(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[meetings.get_current_principal] = _user_principal
    client = TestClient(app)

    summarize_mock = AsyncMock(side_effect=meetings.NoTranscriptError("missing transcript"))
    monkeypatch.setattr(meetings, "summarize_transcript", summarize_mock)

    response = client.post(
        "/meetings/summarize-transcript",
        json={"meeting_id": "meeting-no-transcript", "force": False},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "No transcript available for this meeting."}
    summarize_mock.assert_awaited_once_with("meeting-no-transcript", force=False, linked_accounts_context=None)


def test_summarize_transcript_maps_pending_transcript_to_404(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[meetings.get_current_principal] = _user_principal
    client = TestClient(app)

    summarize_mock = AsyncMock(side_effect=meetings.TranscriptPendingError("pending"))
    monkeypatch.setattr(meetings, "summarize_transcript", summarize_mock)

    response = client.post(
        "/meetings/summarize-transcript",
        json={"meeting_id": "meeting-pending", "force": False},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "No transcript available for this meeting."}
    summarize_mock.assert_awaited_once_with("meeting-pending", force=False, linked_accounts_context=None)


def test_summarize_transcript_maps_unexpected_error_to_502(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[meetings.get_current_principal] = _user_principal
    client = TestClient(app)

    summarize_mock = AsyncMock(side_effect=RuntimeError("upstream failed"))
    monkeypatch.setattr(meetings, "summarize_transcript", summarize_mock)

    response = client.post(
        "/meetings/summarize-transcript",
        json={"meeting_id": "meeting-500", "force": False},
    )

    assert response.status_code == 502
    assert response.json() == {"detail": "Transcript summarization failed."}
    summarize_mock.assert_awaited_once_with("meeting-500", force=False, linked_accounts_context=None)

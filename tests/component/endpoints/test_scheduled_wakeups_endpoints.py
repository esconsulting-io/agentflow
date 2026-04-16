from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import conversations
from framework.middleware.auth0_middleware import Auth0User


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _build_test_app():
    app = FastAPI()
    app.include_router(conversations.router)
    app.dependency_overrides[conversations.get_current_user] = _test_user
    return app


@pytest.mark.core
def test_list_conversation_scheduled_wakeups_returns_note_field():
    app = _build_test_app()
    client = TestClient(app)

    now = datetime.now(timezone.utc)
    store_row = {
        "wakeup_id": "wake_123",
        "conversation_id": "conv_123",
        "tool_call_id": "call_123",
        "note": "follow up after pause",
        "scheduled_seconds": 120,
        "run_at": now,
        "status": "scheduled",
        "attempts": 0,
        "max_attempts": 5,
        "claimed_at": None,
        "completed_at": None,
        "last_error": None,
        "created_at": now,
        "updated_at": now,
    }

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations,
            "list_scheduled_wakeups_for_conversation",
            new=AsyncMock(return_value=[store_row]),
        ) as list_mock,
    ):
        response = client.get("/api/conversations/conv_123/scheduled-wakeups")

    assert response.status_code == 200
    payload = response.json()
    assert len(payload) == 1
    assert payload[0]["wakeup_id"] == "wake_123"
    assert payload[0]["note"] == "follow up after pause"
    assert "wake_reason" not in payload[0]
    list_mock.assert_awaited_once_with(
        conversation_id="conv_123",
        include_terminal=False,
        limit=50,
        offset=0,
    )


@pytest.mark.core
def test_cancel_conversation_scheduled_wakeup_success():
    app = _build_test_app()
    client = TestClient(app)

    wakeup_row = {
        "wakeup_id": "wake_123",
        "conversation_id": "conv_123",
        "tool_call_id": "call_123",
        "note": "follow up",
        "scheduled_seconds": 120,
        "run_at": datetime.now(timezone.utc),
        "status": "scheduled",
        "attempts": 0,
        "max_attempts": 5,
        "claimed_at": None,
        "completed_at": None,
        "last_error": None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations,
            "get_scheduled_wakeup",
            new=AsyncMock(return_value=wakeup_row),
        ),
        patch.object(
            conversations,
            "cancel_scheduled_wakeup",
            new=AsyncMock(return_value=True),
        ) as cancel_mock,
    ):
        response = client.post("/api/conversations/conv_123/scheduled-wakeups/wake_123/cancel")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["wakeup_id"] == "wake_123"
    assert payload["status"] == "cancelled"
    cancel_mock.assert_awaited_once()
    cancel_reason = cancel_mock.await_args.kwargs["reason"]
    assert "auth0|user_123" in cancel_reason


@pytest.mark.core
def test_cancel_conversation_scheduled_wakeup_rejects_terminal_status():
    app = _build_test_app()
    client = TestClient(app)

    wakeup_row = {
        "wakeup_id": "wake_123",
        "conversation_id": "conv_123",
        "tool_call_id": "call_123",
        "note": "follow up",
        "scheduled_seconds": 120,
        "run_at": datetime.now(timezone.utc),
        "status": "completed",
        "attempts": 1,
        "max_attempts": 5,
        "claimed_at": datetime.now(timezone.utc),
        "completed_at": datetime.now(timezone.utc),
        "last_error": None,
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }

    with (
        patch.object(
            conversations,
            "require_conversation_access",
            new=AsyncMock(return_value=None),
        ),
        patch.object(
            conversations,
            "get_scheduled_wakeup",
            new=AsyncMock(return_value=wakeup_row),
        ),
    ):
        response = client.post("/api/conversations/conv_123/scheduled-wakeups/wake_123/cancel")

    assert response.status_code == 409

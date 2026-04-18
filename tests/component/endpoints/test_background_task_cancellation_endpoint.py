from __future__ import annotations

from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import cancellation
from framework.middleware.auth0_middleware import Auth0User


def _test_user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(cancellation.router)
    app.dependency_overrides[cancellation.get_current_user] = _test_user
    return app


@pytest.mark.core
def test_cancel_background_task_cancels_queued_job_immediately():
    app = _build_test_app()
    client = TestClient(app)
    job = {
        "job_id": "tool_call_123",
        "status": "queued",
        "created_by_user_id": "auth0|user_123",
        "metadata": {
            "operation": "tool_async",
            "config": {"tool_call_id": "call_123"},
        },
    }

    with (
        patch.object(cancellation, "get_status", new=AsyncMock(return_value=job)),
        patch.object(cancellation, "mark_cancelled", new=AsyncMock(return_value=True)) as mark_cancelled_mock,
        patch.object(
            cancellation.ExecutionService,
            "update_execution_part_status",
            new=AsyncMock(),
        ) as update_part_mock,
        patch.object(cancellation, "cancel_call", new=AsyncMock()) as cancel_call_mock,
    ):
        response = client.post("/cancel/background-task/tool_call_123")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["status"] == "cancelled"
    mark_cancelled_mock.assert_awaited_once_with("tool_call_123")
    update_part_mock.assert_awaited_once_with("call_123", "cancelled")
    cancel_call_mock.assert_not_awaited()


@pytest.mark.core
def test_cancel_background_task_requests_cancellation_for_processing_job():
    app = _build_test_app()
    client = TestClient(app)
    job = {
        "job_id": "tool_call_456",
        "status": "processing",
        "created_by_user_id": "auth0|user_123",
        "metadata": {
            "operation": "tool_async",
            "config": {"tool_call_id": "call_456"},
        },
    }

    with (
        patch.object(cancellation, "get_status", new=AsyncMock(return_value=job)),
        patch.object(cancellation, "cancel_call", new=AsyncMock(return_value=True)) as cancel_call_mock,
        patch.object(cancellation, "mark_cancelled", new=AsyncMock()) as mark_cancelled_mock,
        patch.object(
            cancellation.ExecutionService,
            "update_execution_part_status",
            new=AsyncMock(),
        ) as update_part_mock,
    ):
        response = client.post("/cancel/background-task/tool_call_456")

    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["status"] == "cancellation_requested"
    cancel_call_mock.assert_awaited_once_with("call_456", tenant="tenant-a", user_id="auth0|user_123")
    mark_cancelled_mock.assert_not_awaited()
    update_part_mock.assert_not_awaited()


@pytest.mark.core
def test_cancel_background_task_rejects_job_owned_by_different_user():
    app = _build_test_app()
    client = TestClient(app)
    job = {
        "job_id": "tool_call_789",
        "status": "queued",
        "created_by_user_id": "auth0|other_user",
        "metadata": {
            "operation": "tool_async",
            "config": {"tool_call_id": "call_789"},
        },
    }

    with patch.object(cancellation, "get_status", new=AsyncMock(return_value=job)):
        response = client.post("/cancel/background-task/tool_call_789")

    assert response.status_code == 403
    assert "does not belong to the current user" in response.json()["detail"]

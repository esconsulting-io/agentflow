from __future__ import annotations

from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import cancellation
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _test_machine_without_cancellation_scope() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|cancellation-client", kind="service"),
        email="machine@example.com",
        tenant_name="tenant-a",
        name="Machine Client",
        principal_type="machine",
        auth0_client_id="client_123",
        token_scopes=[],
    )


def _test_machine_with_cancellation_scope() -> AuthenticatedPrincipal:
    principal = _test_machine_without_cancellation_scope()
    return principal.model_copy(update={"token_scopes": ["agentflow:cancellations"]})


def _build_test_app(current_user_dependency=_test_user) -> FastAPI:
    app = FastAPI()
    app.include_router(cancellation.router)
    app.dependency_overrides[cancellation.get_current_principal] = current_user_dependency
    return app


@pytest.mark.core
def test_cancel_background_task_rejects_unscoped_machine_principal():
    app = _build_test_app(_test_machine_without_cancellation_scope)
    client = TestClient(app)

    response = client.post("/cancel/background-task/tool_call_123")

    assert response.status_code == 403
    assert "agentflow:cancellations" in response.json()["detail"]


@pytest.mark.core
def test_cancel_background_task_allows_scoped_machine_principal():
    app = _build_test_app(_test_machine_with_cancellation_scope)
    client = TestClient(app)
    job = {
        "job_id": "tool_call_123",
        "status": "queued",
        "created_by_user_id": _test_machine_with_cancellation_scope().user_id,
        "metadata": {
            "operation": "tool_async",
            "config": {"tool_call_id": "call_123"},
        },
    }

    with (
        patch.object(cancellation, "get_status", new=AsyncMock(return_value=job)),
        patch.object(cancellation, "mark_cancelled", new=AsyncMock(return_value=True)),
        patch.object(cancellation.ExecutionService, "update_execution_part_status", new=AsyncMock()),
        patch.object(cancellation, "cancel_call", new=AsyncMock()),
    ):
        response = client.post("/cancel/background-task/tool_call_123")

    assert response.status_code == 200


@pytest.mark.core
def test_cancel_background_task_cancels_queued_job_immediately():
    app = _build_test_app()
    client = TestClient(app)
    job = {
        "job_id": "tool_call_123",
        "status": "queued",
        "created_by_user_id": canonical_test_user_id("auth0|user_123"),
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
        "created_by_user_id": canonical_test_user_id("auth0|user_123"),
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
    cancel_call_mock.assert_awaited_once_with(
        "call_456", tenant="tenant-a", user_id=canonical_test_user_id("auth0|user_123")
    )
    mark_cancelled_mock.assert_not_awaited()
    update_part_mock.assert_not_awaited()


@pytest.mark.core
def test_cancel_background_task_rejects_job_owned_by_different_user():
    app = _build_test_app()
    client = TestClient(app)
    job = {
        "job_id": "tool_call_789",
        "status": "queued",
        "created_by_user_id": canonical_test_user_id("auth0|other_user"),
        "metadata": {
            "operation": "tool_async",
            "config": {"tool_call_id": "call_789"},
        },
    }

    with patch.object(cancellation, "get_status", new=AsyncMock(return_value=job)):
        response = client.post("/cancel/background-task/tool_call_789")

    assert response.status_code == 403
    assert "does not belong to the current user" in response.json()["detail"]

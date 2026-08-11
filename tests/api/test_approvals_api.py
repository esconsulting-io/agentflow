import asyncio
from unittest.mock import AsyncMock
import uuid

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import approval as approval_endpoints
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.models.approval_models import (
    ApprovalDecisionOutcome,
    ApprovalRequest,
    ApprovalStatus,
)
from framework.services.approval_manager import ApprovalManager
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.approval_artifacts import install_approval_artifact_store
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.api,
    pytest.mark.integration,
]


async def _build_request(
    *,
    tool_name: str = "restricted_action",
    user_id: str = canonical_test_user_id("auth0|test-user"),
    tool_id: str | None = None,
) -> ApprovalRequest:
    request = await RealTestDataFactory.create_real_approval_request(tool_name=tool_name)
    request.user_id = user_id
    if tool_id is not None:
        request.tool_id = tool_id
    return request


async def _open_pending_request(manager: ApprovalManager, request: ApprovalRequest) -> asyncio.Task:
    task = asyncio.create_task(manager.request_approval(request))
    for _ in range(50):
        if request.id in manager.pending_requests:
            return task
        await asyncio.sleep(0.01)
    raise AssertionError(f"Approval request {request.id} was not registered as pending")


@pytest.fixture
def approval_artifact_store(monkeypatch):
    return install_approval_artifact_store(monkeypatch)


@pytest.fixture
def auth_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test-user"),
        email="test@example.com",
        tenant_name="test-tenant",
    )


@pytest.fixture
def approval_manager() -> ApprovalManager:
    return ApprovalManager()


@pytest.fixture
async def api_client(
    monkeypatch, auth_user: AuthenticatedPrincipal, approval_manager: ApprovalManager, approval_artifact_store
):
    async def _mock_user():
        return auth_user

    app.dependency_overrides[get_current_user] = _mock_user
    monkeypatch.setattr(approval_endpoints, "get_approval_manager", lambda: approval_manager)

    transport = ASGITransport(app=app)
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_get_pending_approvals_returns_paginated_current_user_requests(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    own_request = await _build_request(tool_name="delete_file", user_id=canonical_test_user_id("auth0|test-user"))
    other_request = await _build_request(tool_name="delete_file", user_id=canonical_test_user_id("auth0|other-user"))

    own_task = await _open_pending_request(approval_manager, own_request)
    other_task = await _open_pending_request(approval_manager, other_request)

    try:
        response = await api_client.get("/api/v1/approvals/pending")
        assert response.status_code == 200

        data = response.json()
        assert data["total"] == 1
        assert data["pending"] == 1
        assert data["expired"] == 0
        assert data["page"] == 1
        assert data["page_size"] == 20
        assert [approval["id"] for approval in data["approvals"]] == [own_request.id]
    finally:
        await approval_manager.respond_to_approval(
            request_id=own_request.id,
            status=ApprovalStatus.APPROVED,
            approver_id=canonical_test_user_id("auth0|test-user"),
            reason="Cleanup approval",
        )
        await approval_manager.cancel_approval(
            other_request.id,
            "Cleanup cancel",
            canceller_id=canonical_test_user_id("auth0|other-user"),
        )
        await own_task
        await other_task


@pytest.mark.asyncio
async def test_dashboard_excludes_no_timeout_approval_from_expiring_soon(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    indefinite_seed = await _build_request(tool_name="delete_file")
    indefinite_request = ApprovalRequest.model_validate(
        {
            **indefinite_seed.model_dump(),
            "timeout_seconds": None,
            "expires_at": None,
        }
    )
    timed_request = await _build_request(tool_name="restricted_action")
    timed_request.timeout_seconds = 30
    indefinite_task = await _open_pending_request(approval_manager, indefinite_request)
    timed_task = await _open_pending_request(approval_manager, timed_request)

    try:
        response = await api_client.get("/api/v1/approvals/dashboard/summary")
        assert response.status_code == 200
        assert response.json()["total_pending"] == 2
        assert response.json()["expiring_soon"] == 1
    finally:
        for request in (indefinite_request, timed_request):
            await approval_manager.cancel_approval(
                request.id,
                "Cleanup cancel",
                canceller_id=canonical_test_user_id("auth0|test-user"),
            )
        await indefinite_task
        await timed_task


@pytest.mark.asyncio
async def test_get_approval_request_returns_404_for_missing_request(api_client: AsyncClient):
    response = await api_client.get(f"/api/v1/approvals/{uuid.uuid4()}")
    assert response.status_code == 404
    assert response.json()["detail"] == "Approval request not found"


@pytest.mark.asyncio
async def test_get_approval_request_forbidden_for_non_owner(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(user_id=canonical_test_user_id("auth0|other-user"))
    task = await _open_pending_request(approval_manager, request)

    try:
        response = await api_client.get(f"/api/v1/approvals/{request.id}")
        assert response.status_code == 403
        assert response.json()["detail"] == "Not authorized to view this approval"
    finally:
        await approval_manager.cancel_approval(
            request.id,
            "Cleanup cancel",
            canceller_id=canonical_test_user_id("auth0|other-user"),
        )
        await task


@pytest.mark.asyncio
async def test_respond_to_approval_approves_request(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(tool_name="delete_file")
    task = await _open_pending_request(approval_manager, request)

    response = await api_client.post(
        f"/api/v1/approvals/{request.id}/respond",
        json={"status": "approved", "reason": "Approved for testing"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "message": "Approval request approved successfully",
        "delivery": "applied",
        "approval_id": request.id,
        "status": "approved",
        "approver": canonical_test_user_id("auth0|test-user"),
    }

    result = await task
    assert result.status == ApprovalStatus.APPROVED
    assert result.request_id == request.id
    assert result.approver == canonical_test_user_id("auth0|test-user")
    assert request.id not in approval_manager.pending_requests


@pytest.mark.asyncio
async def test_respond_to_approval_reports_remote_delivery_as_accepted(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
    monkeypatch: pytest.MonkeyPatch,
):
    respond = AsyncMock(return_value=ApprovalDecisionOutcome.ACCEPTED)
    monkeypatch.setattr(approval_manager, "respond_to_approval", respond)

    response = await api_client.post(
        "/api/v1/approvals/approval-remote/respond",
        json={"status": "approved", "reason": "Approved for testing"},
    )

    assert response.status_code == 202
    assert response.json() == {
        "success": True,
        "message": "Approval response accepted for processing",
        "delivery": "accepted",
        "approval_id": "approval-remote",
        "status": "approved",
        "approver": canonical_test_user_id("auth0|test-user"),
    }


@pytest.mark.asyncio
async def test_respond_to_approval_accepts_modified_arguments(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(tool_name="delete_file")
    task = await _open_pending_request(approval_manager, request)

    response = await api_client.post(
        f"/api/v1/approvals/{request.id}/respond",
        json={
            "status": "approved",
            "reason": "Approved with edits",
            "modified_arguments": {"path": "/safe/path.txt"},
        },
    )
    assert response.status_code == 200

    result = await task
    assert result.status == ApprovalStatus.APPROVED
    assert result.modified_arguments == {"path": "/safe/path.txt"}


@pytest.mark.asyncio
async def test_bulk_respond_to_approvals_approves_multiple_requests(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    first_request = await _build_request(tool_name="delete_file")
    second_request = await _build_request(tool_name="restricted_action")
    first_task = await _open_pending_request(approval_manager, first_request)
    second_task = await _open_pending_request(approval_manager, second_request)

    response = await api_client.post(
        "/api/v1/approvals/bulk-respond",
        json={
            "approval_ids": [first_request.id, second_request.id],
            "status": "approved",
            "reason": "Bulk approved for testing",
        },
    )
    assert response.status_code == 200

    data = response.json()
    assert data["successful"] == 2
    assert data["failed"] == 0
    assert data["bulk_status"] == "approved"
    assert sorted(result["approval_id"] for result in data["results"]) == sorted([first_request.id, second_request.id])

    first_result = await first_task
    second_result = await second_task
    assert first_result.status == ApprovalStatus.APPROVED
    assert second_result.status == ApprovalStatus.APPROVED


@pytest.mark.asyncio
async def test_bulk_respond_to_approvals_reports_already_processed_request(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(tool_name="delete_file")
    task = await _open_pending_request(approval_manager, request)
    await approval_manager.cancel_approval(
        request.id, reason="Already handled", canceller_id=canonical_test_user_id("auth0|test-user")
    )
    result = await task
    assert result.status == ApprovalStatus.CANCELLED

    response = await api_client.post(
        "/api/v1/approvals/bulk-respond",
        json={
            "approval_ids": [request.id],
            "status": "approved",
            "reason": "Bulk approved for testing",
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["successful"] == 0
    assert data["failed"] == 1
    assert data["results"] == [
        {
            "approval_id": request.id,
            "success": False,
            "delivery": "rejected",
            "status": "approved",
            "error": "Approval request is expired, unavailable, or already processed",
        }
    ]


@pytest.mark.asyncio
async def test_bulk_respond_to_approvals_does_not_expose_domain_exception_details(api_client: AsyncClient):
    response = await api_client.post(
        "/api/v1/approvals/bulk-respond",
        json={
            "approval_ids": ["password=caller-controlled-diagnostic"],
            "status": "approved",
        },
    )

    assert response.status_code == 200
    assert response.json()["results"][0]["error"] == "Approval request not found"


@pytest.mark.asyncio
async def test_get_tool_approval_stats_uses_tool_id(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    tool_id = "tool-stats-shared"
    request = await _build_request(tool_name="delete_file", tool_id=tool_id)
    task = await _open_pending_request(approval_manager, request)

    await api_client.post(
        f"/api/v1/approvals/{request.id}/respond",
        json={"status": "approved", "reason": "Approved for stats"},
    )
    await task

    response = await api_client.get(f"/api/v1/approvals/tools/{tool_id}/stats")
    assert response.status_code == 200

    data = response.json()
    assert data["tool_id"] == tool_id
    assert data["tool_name"] == "delete_file"
    assert data["total_requests"] == 1
    assert data["approved_count"] == 1
    assert data["denied_count"] == 0


@pytest.mark.asyncio
async def test_get_tool_approval_stats_requires_authentication(monkeypatch, approval_manager: ApprovalManager):
    monkeypatch.setattr("app.middleware.auth0_middleware.settings.DEV_AUTH_BYPASS", False)
    monkeypatch.setattr(approval_endpoints, "get_approval_manager", lambda: approval_manager)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/api/v1/approvals/tools/tool-stats-shared/stats")

    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required"


@pytest.mark.asyncio
async def test_cancel_approval_cancels_pending_request(
    api_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(tool_name="delete_file")
    task = await _open_pending_request(approval_manager, request)

    response = await api_client.delete(f"/api/v1/approvals/{request.id}?reason=Cancelled%20for%20testing")
    assert response.status_code == 200
    assert response.json() == {
        "success": True,
        "message": "Approval request cancelled successfully",
        "delivery": "applied",
        "approval_id": request.id,
        "reason": "Cancelled for testing",
        "cancelled_by": canonical_test_user_id("auth0|test-user"),
    }

    result = await task
    assert result.status == ApprovalStatus.CANCELLED
    assert result.reason == "Cancelled for testing"


@pytest.mark.asyncio
async def test_cancel_approval_returns_404_for_missing_request(api_client: AsyncClient):
    response = await api_client.delete(f"/api/v1/approvals/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["detail"] == "Approval request not found"


@pytest.mark.asyncio
async def test_invalid_status_payload_returns_422(api_client: AsyncClient):
    response = await api_client.post(
        f"/api/v1/approvals/{uuid.uuid4()}/respond",
        json={"status": "invalid_action", "reason": "Bad status"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_backend_owned_status_payload_returns_422(api_client: AsyncClient):
    response = await api_client.post(
        f"/api/v1/approvals/{uuid.uuid4()}/respond",
        json={"status": "timeout", "reason": "Client cannot declare timeout"},
    )
    assert response.status_code == 422

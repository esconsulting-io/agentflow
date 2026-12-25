import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
import uuid

from httpx import AsyncClient
import pytest

from agentflow_core.app.endpoints import approval as approval_endpoints
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.database.connection import tenant_context
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.approval_models import (
    ApprovalDecisionOutcome,
    ApprovalRequest,
    ApprovalStatus,
)
from agentflow_core.tools.approval_manager import ApprovalManager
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
    user_id: str | None = canonical_test_user_id("auth0|test-user"),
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
def approval_admin(auth_user):
    return auth_user.model_copy(update={"token_scopes": (*auth_user.token_scopes, "agentflow:admin")})


@pytest.fixture
def approval_manager() -> ApprovalManager:
    return ApprovalManager()


@pytest.fixture
async def approvals_client(
    api_client,
    monkeypatch,
    auth_user: AuthenticatedPrincipal,
    approval_manager: ApprovalManager,
    approval_artifact_store,
    request,
):
    principal = request.getfixturevalue("approval_admin") if "approval_admin" in request.fixturenames else auth_user
    monkeypatch.setattr(approval_endpoints, "get_approval_manager", lambda: approval_manager)

    # Bind the principal's tenant, as the real auth dependency does for the request and the tool
    # runtime does where it registers approvals; the tests open approvals directly on the manager.
    async with tenant_context(auth_user.tenant_name):
        yield api_client(principal=principal)


async def test_get_pending_approvals_returns_paginated_current_user_requests(
    approvals_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    own_request = await _build_request(tool_name="delete_file", user_id=canonical_test_user_id("auth0|test-user"))
    other_request = await _build_request(tool_name="delete_file", user_id=canonical_test_user_id("auth0|other-user"))

    own_task = await _open_pending_request(approval_manager, own_request)
    other_task = await _open_pending_request(approval_manager, other_request)

    try:
        response = await approvals_client.get("/api/v1/approvals/pending")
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


async def test_pending_approvals_page_by_cursor_across_stored_and_process_local_requests(
    approvals_client: AsyncClient,
    approval_manager: ApprovalManager,
    auth_user: AuthenticatedPrincipal,
):
    now = datetime.now(timezone.utc)
    owner = canonical_test_user_id("auth0|test-user")
    oldest = (await _build_request(user_id=owner)).model_copy(update={"timestamp": now - timedelta(minutes=3)})
    newest = (await _build_request(user_id=owner)).model_copy(update={"timestamp": now - timedelta(minutes=1)})
    for stored in (oldest, newest):
        await ArtifactService.create_approval_artifact(stored)
    # No conversation, so no durable row: only this process can list it, between the two stored ones.
    local = (await _build_request(user_id=owner)).model_copy(
        update={"conversation_id": None, "timestamp": now - timedelta(minutes=2)}
    )
    approval_manager.pending_requests[local.id] = local
    approval_manager.request_tenants[local.id] = auth_user.tenant_name

    seen: list[str] = []
    cursor = None
    for _ in range(3):
        params = {"page_size": 1, **({"cursor": cursor} if cursor else {})}
        data = (await approvals_client.get("/api/v1/approvals/pending", params=params)).json()
        assert (data["total"], data["pending"], data["expired"]) == (3, 3, 0)
        seen.extend(approval["id"] for approval in data["approvals"])
        cursor = data["next_cursor"]
        assert data["has_more"] is (cursor is not None)
    assert seen == [newest.id, local.id, oldest.id]
    assert cursor is None

    first = (await approvals_client.get("/api/v1/approvals/pending", params={"page_size": 1})).json()
    mismatched = await approvals_client.get(
        "/api/v1/approvals/pending", params={"cursor": first["next_cursor"], "tool_name": "other_tool"}
    )
    assert mismatched.status_code == 400
    # Old clients still page by number for one release (ES-1039): page 2 is the cursor walk's second row.
    legacy = (await approvals_client.get("/api/v1/approvals/pending", params={"page": 2, "page_size": 1})).json()
    assert [approval["id"] for approval in legacy["approvals"]] == [local.id]
    both = await approvals_client.get(
        "/api/v1/approvals/pending", params={"page": 2, "page_size": 1, "cursor": first["next_cursor"]}
    )
    assert both.status_code == 400


async def test_get_approval_request_returns_404_for_missing_request(approvals_client: AsyncClient):
    response = await approvals_client.get(f"/api/v1/approvals/{uuid.uuid4()}")
    assert response.status_code == 404
    assert response.json()["detail"] == "Approval request not found"


async def test_get_approval_request_forbidden_for_non_owner(approvals_client: AsyncClient):
    request = await _build_request(user_id=canonical_test_user_id("auth0|other-user"))
    await ArtifactService.create_approval_artifact(request)

    response = await approvals_client.get(f"/api/v1/approvals/{request.id}")
    assert response.status_code == 403
    assert response.json()["detail"] == "Not authorized to view this approval"


async def test_ownerless_approval_cannot_be_persisted(approvals_client: AsyncClient):
    request = await _build_request(user_id=None)
    with pytest.raises(ValueError, match="content.user_id"):
        await ArtifactService.create_approval_artifact(request)

    response = await approvals_client.get(f"/api/v1/approvals/{request.id}")
    assert response.status_code == 404


async def test_respond_to_approval_approves_request(
    approvals_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(tool_name="delete_file")
    task = await _open_pending_request(approval_manager, request)

    response = await approvals_client.post(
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


@pytest.mark.parametrize(
    "status",
    [
        ApprovalStatus.APPROVED,
        ApprovalStatus.DENIED,
        ApprovalStatus.TIMEOUT,
        ApprovalStatus.CANCELLED,
        ApprovalStatus.ORPHANED,
    ],
)
async def test_conflicting_decision_returns_the_durable_approval_outcome(approvals_client, auth_user, status):
    request = ApprovalRequest(
        id=str(uuid.uuid4()),
        tool_id="search",
        tool_name="search",
        arguments={},
        conversation_id="conv_test",
        user_id=auth_user.user_id,
        timeout_seconds=30,
    )
    await ArtifactService.create_approval_artifact(request)
    await ArtifactService.update_approval_artifact_state(
        request.id,
        {
            "status": status.value,
            "reason": "settled",
            "approver": auth_user.user_id,
            "modified_arguments": None,
            "responded_at": request.timestamp.isoformat(),
            "response_time_seconds": 0.0,
            "escalated": False,
        },
    )
    response = await approvals_client.post(f"/api/v1/approvals/{request.id}/respond", json={"status": "approved"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "approval_resolved"
    assert response.json()["detail"]["approval_status"] == status.value
    expected_ms = 0 if status in {ApprovalStatus.APPROVED, ApprovalStatus.DENIED} else None
    assert response.json()["detail"]["approval_wait_ms"] == expected_ms


async def test_pending_coordination_failure_is_retryable_not_a_terminal_approval(
    approvals_client, approval_manager, auth_user, monkeypatch
):
    request = ApprovalRequest(
        id=str(uuid.uuid4()),
        tool_id="search",
        tool_name="search",
        arguments={},
        conversation_id="conv_test",
        user_id=auth_user.user_id,
    )
    await ArtifactService.create_approval_artifact(request)
    monkeypatch.setattr(
        approval_manager, "respond_to_approval", AsyncMock(return_value=ApprovalDecisionOutcome.REJECTED)
    )
    response = await approvals_client.post(f"/api/v1/approvals/{request.id}/respond", json={"status": "approved"})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "approval_resolution_pending"
    assert (await ArtifactService.get_approval_request(request.id)).status == ApprovalStatus.PENDING


async def test_respond_to_approval_reports_remote_delivery_as_accepted(
    approvals_client: AsyncClient,
    approval_manager: ApprovalManager,
    monkeypatch: pytest.MonkeyPatch,
):
    respond = AsyncMock(return_value=ApprovalDecisionOutcome.ACCEPTED)
    monkeypatch.setattr(approval_manager, "respond_to_approval", respond)

    response = await approvals_client.post(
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


async def test_preflight_argument_edit_returns_422_without_consuming_the_approval(approvals_client, approval_manager):
    request = await _build_request(tool_name="previewed-action")
    request.arguments_editable = False
    task = await _open_pending_request(approval_manager, request)
    route = f"/api/v1/approvals/{request.id}/respond"
    rejected = await approvals_client.post(
        route, json={"status": "approved", "modified_arguments": {"path": "changed"}}
    )
    assert rejected.status_code == 422
    assert not task.done()
    accepted = await approvals_client.post(route, json={"status": "approved"})
    assert accepted.status_code == 200
    assert (await task).status == ApprovalStatus.APPROVED


async def test_respond_to_approval_accepts_modified_arguments(
    approvals_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(tool_name="delete_file")
    task = await _open_pending_request(approval_manager, request)

    response = await approvals_client.post(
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


async def test_bulk_respond_to_approvals_approves_multiple_requests(
    approval_admin,
    approvals_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    first_request = await _build_request(tool_name="delete_file")
    second_request = await _build_request(tool_name="restricted_action")
    first_task = await _open_pending_request(approval_manager, first_request)
    second_task = await _open_pending_request(approval_manager, second_request)

    for invalid in ([first_request.id, first_request.id], [first_request.id, *(str(i) for i in range(100))]):
        rejected = await approvals_client.post(
            "/api/v1/approvals/bulk-respond", json={"approval_ids": invalid, "status": "approved"}
        )
        assert rejected.status_code == 422
        assert not first_task.done() and not second_task.done()

    response = await approvals_client.post(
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


async def test_bulk_respond_to_approvals_reports_already_processed_request(
    approval_admin,
    approvals_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(tool_name="delete_file")
    task = await _open_pending_request(approval_manager, request)
    await approval_manager.cancel_approval(
        request.id, reason="Already handled", canceller_id=canonical_test_user_id("auth0|test-user")
    )
    result = await task
    assert result.status == ApprovalStatus.CANCELLED

    response = await approvals_client.post(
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


async def test_bulk_respond_to_approvals_does_not_expose_domain_exception_details(
    approvals_client: AsyncClient, approval_admin
):
    response = await approvals_client.post(
        "/api/v1/approvals/bulk-respond",
        json={
            "approval_ids": ["password=caller-controlled-diagnostic"],
            "status": "approved",
        },
    )

    assert response.status_code == 200
    assert response.json()["results"][0]["error"] == "Approval request not found"


async def test_cancel_approval_cancels_pending_request(
    approvals_client: AsyncClient,
    approval_manager: ApprovalManager,
):
    request = await _build_request(tool_name="delete_file")
    task = await _open_pending_request(approval_manager, request)

    response = await approvals_client.delete(f"/api/v1/approvals/{request.id}?reason=Cancelled%20for%20testing")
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


async def test_cancel_approval_returns_404_for_missing_request(approvals_client: AsyncClient):
    response = await approvals_client.delete(f"/api/v1/approvals/{uuid.uuid4()}")

    assert response.status_code == 404
    assert response.json()["detail"] == "Approval request not found"


async def test_invalid_status_payload_returns_422(approvals_client: AsyncClient):
    response = await approvals_client.post(
        f"/api/v1/approvals/{uuid.uuid4()}/respond",
        json={"status": "invalid_action", "reason": "Bad status"},
    )
    assert response.status_code == 422


async def test_backend_owned_status_payload_returns_422(approvals_client: AsyncClient):
    response = await approvals_client.post(
        f"/api/v1/approvals/{uuid.uuid4()}/respond",
        json={"status": "timeout", "reason": "Client cannot declare timeout"},
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", "/api/v1/approvals/tools/example/stats", None),
        ("GET", "/api/v1/approvals/dashboard/summary", None),
        ("POST", "/api/v1/approvals/bulk-respond", {"approval_ids": ["example"], "status": "approved"}),
    ],
)
async def test_approval_administration_rejects_non_admin_before_accessing_tenant_state(
    approvals_client, monkeypatch, method, path, body
):
    manager = AsyncMock()
    monkeypatch.setattr(approval_endpoints, "get_approval_manager", lambda: manager)
    response = await approvals_client.request(method, path, json=body)
    assert response.status_code == 403
    message = "Tenant admin permission required for approval administration."
    if method == "POST":
        # The mutating route refuses through its TENANT_ADMIN registry policy: a coded ApiError (SEC-2, ERR-1).
        assert (response.json()["code"], response.json()["message"]) == ("permission_denied", message)
    else:
        assert response.json()["detail"] == message
    manager.get_approval_statistics.assert_not_awaited()
    manager.get_all_statistics.assert_not_awaited()
    manager.get_dashboard_statistics.assert_not_awaited()
    manager.respond_to_approval.assert_not_awaited()


@pytest.mark.parametrize(
    ("path", "message"),
    [
        (
            "/api/v1/approvals/dashboard/summary",
            "The approval dashboard summary is temporarily unavailable. Try again shortly.",
        ),
        (
            "/api/v1/approvals/tools/tool-test/stats",
            "Approval statistics for this tool are temporarily unavailable. Try again shortly.",
        ),
    ],
)
async def test_approval_statistics_failure_is_retryable_and_never_a_zero_summary(
    approvals_client, approval_admin, approval_manager, monkeypatch, path, message
):
    from agentflow_core.approvals.approval_statistics import ApprovalStatisticsUnavailable

    for method in ("get_dashboard_statistics", "get_approval_statistics"):
        monkeypatch.setattr(
            approval_manager,
            method,
            AsyncMock(side_effect=ApprovalStatisticsUnavailable("Approval statistics are temporarily unavailable")),
        )
    response = await approvals_client.get(path)
    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    assert response.json()["detail"] == message

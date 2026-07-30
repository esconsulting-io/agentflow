import asyncio
import contextlib
import uuid

import pytest

from framework.models.approval_models import (
    ApprovalDecisionOutcome,
    ApprovalDeniedError,
    ApprovalNotFoundError,
    ApprovalPermissionError,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalTimeoutError,
)
from framework.services.approval_manager import ApprovalManager
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.approval_artifacts import install_approval_artifact_store
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]

_APPROVER_ID = canonical_test_user_id("approval-workflow-approver")
_DENYING_APPROVER_ID = canonical_test_user_id("approval-workflow-denier")
_UNAUTHORIZED_APPROVER_ID = canonical_test_user_id("approval-workflow-unauthorized")


async def _build_request(
    *,
    tool_name: str = "restricted_action",
    user_id: str = _APPROVER_ID,
    tool_id: str | None = None,
) -> ApprovalRequest:
    request = await RealTestDataFactory.create_real_approval_request(tool_name=tool_name)
    request.user_id = user_id
    if tool_id is not None:
        request.tool_id = tool_id
    return request


async def _open_pending_request(
    manager: ApprovalManager,
    request: ApprovalRequest,
    *,
    escalate_on_timeout: bool = False,
) -> asyncio.Task:
    task = asyncio.create_task(
        manager.request_approval(
            request,
            escalate_on_timeout=escalate_on_timeout,
        )
    )
    await asyncio.sleep(0)
    assert request.id in manager.pending_requests
    return task


@pytest.fixture(autouse=True)
def approval_artifact_store(monkeypatch):
    return install_approval_artifact_store(monkeypatch)


@pytest.fixture
def approval_manager() -> ApprovalManager:
    return ApprovalManager()


@pytest.mark.asyncio
async def test_complete_approval_lifecycle_with_approval(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="execute_privileged_command")
    task = await _open_pending_request(approval_manager, request)

    assert request.id in approval_manager.pending_requests
    pending_request = approval_manager.pending_requests[request.id]
    assert pending_request.status == ApprovalStatus.PENDING
    assert pending_request.tool_name == request.tool_name

    success = await approval_manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id=_APPROVER_ID,
        reason="Approved for testing purposes",
    )
    assert success == ApprovalDecisionOutcome.APPLIED

    result = await task
    assert result.status == ApprovalStatus.APPROVED
    assert result.request_id == request.id
    assert result.approver == _APPROVER_ID
    assert result.reason == "Approved for testing purposes"
    assert request.id not in approval_manager.pending_requests

    stats = await approval_manager.get_approval_statistics(request.tool_id)
    assert stats is not None
    assert stats.total_requests == 1
    assert stats.approved_count == 1


@pytest.mark.asyncio
async def test_complete_approval_lifecycle_with_denial(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="delete_database", user_id=_DENYING_APPROVER_ID)
    task = await _open_pending_request(approval_manager, request)

    success = await approval_manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.DENIED,
        approver_id=_DENYING_APPROVER_ID,
        reason="Too risky - database deletion not allowed",
    )
    assert success == ApprovalDecisionOutcome.APPLIED

    with pytest.raises(ApprovalDeniedError) as exc_info:
        await task

    assert request.id in str(exc_info.value)
    assert _DENYING_APPROVER_ID in str(exc_info.value)

    stats = await approval_manager.get_approval_statistics(request.tool_id)
    assert stats is not None
    assert stats.denied_count == 1


@pytest.mark.asyncio
async def test_approval_timeout(approval_manager: ApprovalManager, monkeypatch):
    request = await _build_request(tool_name="slow_operation")
    request.timeout_seconds = 30
    timeout_gate = asyncio.Event()
    handle_timeout = approval_manager._handle_request_timeout

    async def _handle_timeout_when_released(
        request_id: str,
        _timeout_seconds: int,
        escalate_on_timeout: bool = False,
    ) -> None:
        await timeout_gate.wait()
        await handle_timeout(request_id, 0, escalate_on_timeout)

    monkeypatch.setattr(approval_manager, "_handle_request_timeout", _handle_timeout_when_released)
    task = await _open_pending_request(approval_manager, request)
    timeout_gate.set()
    with pytest.raises(ApprovalTimeoutError) as exc_info:
        await task

    assert request.id in str(exc_info.value)
    assert request.id not in approval_manager.pending_requests

    stats = await approval_manager.get_approval_statistics(request.tool_id)
    assert stats is not None
    assert stats.timeout_count == 1


@pytest.mark.asyncio
async def test_approval_permission_validation(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="admin_only_operation")
    task = await _open_pending_request(approval_manager, request)

    unauthorized_pending = await approval_manager.get_pending_approvals(approver_id=_UNAUTHORIZED_APPROVER_ID)
    assert all(req.id != request.id for req in unauthorized_pending)

    authorized_pending = await approval_manager.get_pending_approvals(approver_id=_APPROVER_ID)
    assert any(req.id == request.id for req in authorized_pending)

    with pytest.raises(ApprovalPermissionError):
        await approval_manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id=_UNAUTHORIZED_APPROVER_ID,
        )

    await approval_manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id=_APPROVER_ID,
        reason="Authorized admin approval",
    )
    result = await task
    assert result.status == ApprovalStatus.APPROVED
    assert result.approver == _APPROVER_ID


@pytest.mark.asyncio
async def test_approval_request_not_found_error(approval_manager: ApprovalManager):
    missing_id = str(uuid.uuid4())
    with pytest.raises(ApprovalNotFoundError) as exc_info:
        await approval_manager.respond_to_approval(
            request_id=missing_id,
            status=ApprovalStatus.APPROVED,
            approver_id=_APPROVER_ID,
            reason="Trying to approve non-existent request",
        )

    assert missing_id in str(exc_info.value)
    assert "not found" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_pending_approvals_survive_manager_recreation(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="restart_safe_operation")
    task = await _open_pending_request(approval_manager, request)

    recreated_manager = ApprovalManager()

    try:
        pending = await recreated_manager.get_pending_approvals(approver_id=_APPROVER_ID)
        assert any(persisted.id == request.id for persisted in pending)
    finally:
        await approval_manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id=_APPROVER_ID,
            reason="Cleanup approval after recreation check",
        )
        await task


@pytest.mark.asyncio
async def test_approval_escalation_on_timeout(monkeypatch):
    manager = ApprovalManager()
    request = await _build_request(tool_name="escalation_test")
    request.timeout_seconds = 30
    timeout_gate = asyncio.Queue()
    escalation_observed = asyncio.Event()
    handle_timeout = manager._handle_request_timeout

    async def _handle_timeout_when_released(
        request_id: str,
        _timeout_seconds: int,
        escalate_on_timeout: bool = False,
    ) -> None:
        await timeout_gate.get()
        await handle_timeout(request_id, 0, escalate_on_timeout)
        pending = await manager.get_approval_request(request_id)
        if pending is not None and pending.escalated:
            escalation_observed.set()

    monkeypatch.setattr(manager, "_handle_request_timeout", _handle_timeout_when_released)
    task = await _open_pending_request(
        manager,
        request,
        escalate_on_timeout=True,
    )
    timeout_gate.put_nowait(None)
    try:
        await asyncio.wait_for(escalation_observed.wait(), timeout=1)
        pending = await manager.get_approval_request(request.id)
        assert pending is not None
        assert pending.escalated is True
        assert task.done() is False
        timeout_gate.put_nowait(None)
        with pytest.raises(ApprovalTimeoutError):
            await task
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

import asyncio
from datetime import datetime, timedelta, timezone
import time
import uuid

import pytest

from framework.database.base import ArtifactData
from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalDeniedError,
    ApprovalNotFoundError,
    ApprovalPermissionError,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalTimeoutError,
    BypassContext,
    EnvironmentType,
)
from framework.services.approval_manager import ApprovalManager
from framework.services.bypass_manager import BypassManager, get_bypass_manager, set_bypass_manager
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
]


class _NoBypassManager(BypassManager):
    """Approval integration tests need real gating, not pytest auto-bypass."""

    def _detect_environment(self) -> BypassContext:
        return BypassContext(
            environment=EnvironmentType.API,
            interactive_session=True,
            test_mode=False,
            force_bypass=False,
        )


async def _build_request(
    *,
    tool_name: str = "restricted_action",
    user_id: str = "test_user",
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


@pytest.fixture(autouse=True)
def approval_artifact_store(monkeypatch) -> dict[str, ArtifactData]:
    store: dict[str, ArtifactData] = {}

    async def _create_artifact(
        conversation_id: str,
        artifact_type: str,
        content: dict,
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: dict | None = None,
    ) -> ArtifactData:
        now = datetime.now(timezone.utc)
        artifact = ArtifactData(
            artifact_id=artifact_id or f"art_{uuid.uuid4().hex[:12]}",
            conversation_id=conversation_id,
            artifact_type=artifact_type,
            content=content,
            state=state or {},
            created_by_part_id=created_by_part_id,
            updated_by_part_id=None,
            created_at=now,
            updated_at=now,
        )
        store[artifact.artifact_id] = artifact
        return artifact

    async def _get_artifact(artifact_id: str) -> ArtifactData | None:
        return store.get(artifact_id)

    async def _get_artifacts_by_type(
        artifact_type: str,
        conversation_id: str | None = None,
    ) -> list[ArtifactData]:
        return [
            artifact
            for artifact in store.values()
            if artifact.artifact_type == artifact_type
            and (conversation_id is None or artifact.conversation_id == conversation_id)
        ]

    async def _update_artifact_state(
        artifact_id: str,
        state: dict,
    ) -> ArtifactData | None:
        artifact = store.get(artifact_id)
        if artifact is None:
            return None
        artifact.state = {**artifact.state, **state}
        artifact.updated_at = datetime.now(timezone.utc)
        store[artifact_id] = artifact
        return artifact

    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.create_artifact",
        _create_artifact,
    )
    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifact",
        _get_artifact,
    )
    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.get_artifacts_by_type",
        _get_artifacts_by_type,
    )
    monkeypatch.setattr(
        "framework.services.artifact_service.ArtifactService.update_artifact_state",
        _update_artifact_state,
    )
    return store


@pytest.fixture(autouse=True)
def no_bypass():
    original_manager = get_bypass_manager()
    set_bypass_manager(_NoBypassManager())
    try:
        yield
    finally:
        set_bypass_manager(original_manager)


@pytest.fixture
def approval_manager() -> ApprovalManager:
    manager = ApprovalManager()
    manager.default_config = ApprovalConfig(timeout_seconds=30, auto_approve_after_success=0)
    return manager


@pytest.mark.asyncio
async def test_complete_approval_lifecycle_with_approval(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="execute_privileged_command", user_id="test_user")
    task = await _open_pending_request(approval_manager, request)

    assert request.id in approval_manager.pending_requests
    pending_request = approval_manager.pending_requests[request.id]
    assert pending_request.status == ApprovalStatus.PENDING
    assert pending_request.tool_name == request.tool_name

    success = await approval_manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id="test_user",
        reason="Approved for testing purposes",
    )
    assert success is True

    result = await task
    assert result.status == ApprovalStatus.APPROVED
    assert result.request_id == request.id
    assert result.approver == "test_user"
    assert result.reason == "Approved for testing purposes"
    assert request.id not in approval_manager.pending_requests

    stats = await approval_manager.get_approval_statistics(request.tool_id)
    assert stats is not None
    assert stats.total_requests == 1
    assert stats.approved_count == 1


@pytest.mark.asyncio
async def test_complete_approval_lifecycle_with_denial(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="delete_database", user_id="security_admin")
    task = await _open_pending_request(approval_manager, request)

    success = await approval_manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.DENIED,
        approver_id="security_admin",
        reason="Too risky - database deletion not allowed",
    )
    assert success is True

    with pytest.raises(ApprovalDeniedError) as exc_info:
        await task

    assert request.id in str(exc_info.value)
    assert "security_admin" in str(exc_info.value)

    stats = await approval_manager.get_approval_statistics(request.tool_id)
    assert stats is not None
    assert stats.denied_count == 1


@pytest.mark.asyncio
async def test_approval_timeout_with_real_timer(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="slow_operation")
    request.timeout_seconds = 1
    request.expires_at = datetime.now(timezone.utc) + timedelta(seconds=1)

    start_time = time.time()
    with pytest.raises(ApprovalTimeoutError) as exc_info:
        await approval_manager.request_approval(request)
    elapsed = time.time() - start_time

    assert elapsed >= 1.0
    assert elapsed < 3.0
    assert request.id in str(exc_info.value)
    assert request.id not in approval_manager.pending_requests

    stats = await approval_manager.get_approval_statistics(request.tool_id)
    assert stats is not None
    assert stats.timeout_count == 1


@pytest.mark.asyncio
async def test_approval_permission_validation(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="admin_only_operation", user_id="admin_user")
    task = await _open_pending_request(approval_manager, request)

    unauthorized_pending = await approval_manager.get_pending_approvals(approver_id="unauthorized_user")
    assert all(req.id != request.id for req in unauthorized_pending)

    authorized_pending = await approval_manager.get_pending_approvals(approver_id="admin_user")
    assert any(req.id == request.id for req in authorized_pending)

    with pytest.raises(ApprovalPermissionError):
        await approval_manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="unauthorized_user",
        )

    await approval_manager.respond_to_approval(
        request_id=request.id,
        status=ApprovalStatus.APPROVED,
        approver_id="admin_user",
        reason="Authorized admin approval",
    )
    result = await task
    assert result.status == ApprovalStatus.APPROVED
    assert result.approver == "admin_user"


@pytest.mark.asyncio
async def test_approval_request_not_found_error(approval_manager: ApprovalManager):
    missing_id = str(uuid.uuid4())
    with pytest.raises(ApprovalNotFoundError) as exc_info:
        await approval_manager.respond_to_approval(
            request_id=missing_id,
            status=ApprovalStatus.APPROVED,
            approver_id="test_approver",
            reason="Trying to approve non-existent request",
        )

    assert missing_id in str(exc_info.value)
    assert "not found" in str(exc_info.value).lower()


@pytest.mark.asyncio
async def test_pending_approvals_survive_manager_recreation(approval_manager: ApprovalManager):
    request = await _build_request(tool_name="restart_safe_operation", user_id="test_user")
    task = await _open_pending_request(approval_manager, request)

    recreated_manager = ApprovalManager()
    recreated_manager.default_config = ApprovalConfig(timeout_seconds=30, auto_approve_after_success=0)

    try:
        pending = await recreated_manager.get_pending_approvals(approver_id="test_user")
        assert any(persisted.id == request.id for persisted in pending)
    finally:
        await approval_manager.respond_to_approval(
            request_id=request.id,
            status=ApprovalStatus.APPROVED,
            approver_id="test_user",
            reason="Cleanup approval after recreation check",
        )
        await task


@pytest.mark.asyncio
async def test_approval_auto_approve_after_success():
    manager = ApprovalManager()
    manager.default_config = ApprovalConfig(timeout_seconds=30, auto_approve_after_success=2)
    shared_tool_id = "shared_auto_approve_tool"

    request1 = await _build_request(tool_name="auto_approve_test_tool", tool_id=shared_tool_id, user_id="admin")
    task1 = await _open_pending_request(manager, request1)
    await manager.respond_to_approval(
        request_id=request1.id,
        status=ApprovalStatus.APPROVED,
        approver_id="admin",
        reason="First approval",
    )
    result1 = await task1
    assert result1.status == ApprovalStatus.APPROVED

    request2 = await _build_request(tool_name="auto_approve_test_tool", tool_id=shared_tool_id, user_id="admin")
    task2 = await _open_pending_request(manager, request2)
    await manager.respond_to_approval(
        request_id=request2.id,
        status=ApprovalStatus.APPROVED,
        approver_id="admin",
        reason="Second approval",
    )
    result2 = await task2
    assert result2.status == ApprovalStatus.APPROVED

    request3 = await _build_request(tool_name="auto_approve_test_tool", tool_id=shared_tool_id, user_id="admin")
    result3 = await manager.request_approval(request3)
    assert result3.status == ApprovalStatus.APPROVED
    assert result3.auto_approved is True
    assert request3.id not in manager.pending_requests


@pytest.mark.asyncio
async def test_approval_escalation_on_timeout():
    manager = ApprovalManager()
    manager.default_config = ApprovalConfig(
        timeout_seconds=30,
        auto_approve_after_success=0,
        escalate_on_timeout=True,
    )
    request = await _build_request(tool_name="escalation_test")
    request.timeout_seconds = 1
    request.expires_at = datetime.now(timezone.utc) + timedelta(seconds=1)

    escalated_requests: list[str] = []

    async def _mock_escalate(req_id: str):
        escalated_requests.append(req_id)

    manager.escalate_timeout = _mock_escalate

    with pytest.raises(ApprovalTimeoutError):
        await manager.request_approval(request)

    assert escalated_requests == [request.id]

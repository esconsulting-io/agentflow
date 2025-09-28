#!/usr/bin/env python3
"""
REAL Approval System Integration Tests

These tests validate ACTUAL approval workflows with REAL data and REAL business logic.

Following our testing guidelines:
✅ Tests real workflows and state changes
✅ Uses actual data created by test fixtures
✅ Validates business logic, not just HTTP status
✅ Tests error scenarios with real failing conditions
✅ Would catch regressions in approval features

❌ NO ping tests that just check 200 status
❌ NO fake hardcoded IDs like "test-approval-123"
❌ NO trivial assertions that pass with any JSON
❌ NO tests that skip when services are configured
"""

import asyncio
import os
import tempfile
import time
from datetime import datetime, timedelta

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,  # These tests require real services
    pytest.mark.slow,      # Real workflows take time
]

from framework.models.approval_models import (
    ApprovalConfig,
    ApprovalDeniedError,
    ApprovalNotFoundError,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalStatus,
    ApprovalTimeoutError,
    RiskLevel,
)
from framework.services.approval_manager import ApprovalManager
from tests.utils.real_data_factory import RealTestDataFactory, TestDataValidator


class TestRealApprovalWorkflows:
    """Test REAL approval workflows with ACTUAL business logic validation."""

    @pytest.fixture
    async def approval_manager(self):
        """Create a REAL approval manager for testing."""
        manager = await RealTestDataFactory.create_approval_manager_with_config(
            timeout_seconds=5,  # Short timeout for test speed
            auto_approve_after_success=0
        )
        yield manager
        # Cleanup: Cancel any pending requests
        for request_id in list(manager.pending_requests.keys()):
            try:
                await manager.cancel_approval(request_id)
            except Exception:
                pass

    @pytest.fixture
    async def real_approval_request(self):
        """Create a REAL approval request with actual data."""
        request = await RealTestDataFactory.create_real_approval_request(
            tool_name="delete_sensitive_file",
            risk_level=RiskLevel.HIGH
        )

        # Validate that we created REAL data, not fake
        TestDataValidator.validate_approval_request(request)
        return request

    async def test_complete_approval_lifecycle_with_approval(self, approval_manager: ApprovalManager):
        """
        Test COMPLETE approval lifecycle from request to approval.

        This tests REAL business logic: request → approve → verify state changes.
        """
        # Setup: Create REAL approval request
        request = await RealTestDataFactory.create_real_approval_request(
            tool_name="execute_privileged_command",
            risk_level=RiskLevel.HIGH
        )

        # Validate we have real test data
        assert request.id is not None
        assert len(request.id) > 10  # Real UUID, not fake "test-123"
        assert request.tool_name == "execute_privileged_command"
        assert request.risk_level == RiskLevel.HIGH
        assert request.timestamp > datetime.utcnow() - timedelta(minutes=1)

        # Action: Submit approval request (async)
        approval_task = asyncio.create_task(
            approval_manager.request_approval(request)
        )

        # Wait briefly to ensure request is registered
        await asyncio.sleep(0.1)

        # Verify: Request is actually pending in the system
        assert request.id in approval_manager.pending_requests
        pending_request = approval_manager.pending_requests[request.id]
        assert pending_request.status == ApprovalStatus.PENDING
        assert pending_request.tool_name == request.tool_name

        # Action: Approve the request (this is the business logic we're testing)
        response = await approval_manager.respond_to_approval(
            approval_id=request.id,
            approved=True,
            approver_id="test_approver",
            reason="Approved for testing purposes"
        )

        # Wait for the approval task to complete
        approval_result = await approval_task

        # Assert: REAL business logic validation
        assert response.status == ApprovalStatus.APPROVED
        assert response.approver_id == "test_approver"
        assert response.reason == "Approved for testing purposes"
        assert response.approval_id == request.id

        assert approval_result.status == ApprovalStatus.APPROVED
        assert approval_result.approved is True

        # Assert: State changes occurred in the system
        assert request.id not in approval_manager.pending_requests  # Cleaned up

        # Assert: Statistics were updated (real business logic)
        stats = approval_manager.get_approval_stats(request.tool_name)
        assert stats.total_requests >= 1
        assert stats.approved_count >= 1

    async def test_complete_approval_lifecycle_with_denial(self, approval_manager: ApprovalManager):
        """
        Test COMPLETE approval lifecycle from request to denial.

        This tests REAL error handling and denial logic.
        """
        # Setup: Create REAL approval request
        request = await RealTestDataFactory.create_real_approval_request(
            tool_name="delete_database",
            risk_level=RiskLevel.HIGH
        )

        # Action: Submit approval request (async)
        approval_task = asyncio.create_task(
            approval_manager.request_approval(request)
        )

        await asyncio.sleep(0.1)  # Let request register

        # Action: DENY the request (test denial business logic)
        response = await approval_manager.respond_to_approval(
            approval_id=request.id,
            approved=False,
            approver_id="security_admin",
            reason="Too risky - database deletion not allowed"
        )

        # The approval task should complete with denial
        approval_result = await approval_task

        # Assert: REAL denial business logic
        assert response.status == ApprovalStatus.DENIED
        assert response.approved is False
        assert response.reason == "Too risky - database deletion not allowed"

        assert approval_result.status == ApprovalStatus.DENIED
        assert approval_result.approved is False

        # Assert: Statistics reflect denial (real data tracking)
        stats = approval_manager.get_approval_stats(request.tool_name)
        assert stats.denied_count >= 1

    async def test_approval_timeout_with_real_timer(self, approval_manager: ApprovalManager):
        """
        Test REAL approval timeout behavior.

        This tests actual timeout logic, not fake timeout simulation.
        """
        # Setup: Create request with SHORT timeout for testing
        request = await RealTestDataFactory.create_real_approval_request(
            tool_name="slow_operation",
            risk_level=RiskLevel.MEDIUM
        )
        request.timeout_seconds = 2  # Very short timeout for test
        request.expires_at = datetime.utcnow() + timedelta(seconds=2)

        # Action: Submit request but DON'T respond (let it timeout)
        start_time = time.time()

        with pytest.raises(ApprovalTimeoutError) as exc_info:
            await approval_manager.request_approval(request)

        end_time = time.time()
        elapsed = end_time - start_time

        # Assert: REAL timeout occurred
        assert elapsed >= 2.0  # Actually waited for timeout
        assert elapsed < 4.0   # Didn't wait too long

        assert "timed out" in str(exc_info.value).lower()
        assert request.id in str(exc_info.value)

        # Assert: Request was actually removed from pending
        assert request.id not in approval_manager.pending_requests

        # Assert: Statistics reflect timeout
        stats = approval_manager.get_approval_stats(request.tool_name)
        assert stats.timeout_count >= 1

    async def test_bulk_approval_operations_with_real_data(self, approval_manager: ApprovalManager):
        """
        Test bulk approval operations with MULTIPLE real requests.

        This tests actual bulk processing logic.
        """
        # Setup: Create MULTIPLE real approval requests
        requests = []
        for i in range(3):
            request = await RealTestDataFactory.create_real_approval_request(
                tool_name=f"bulk_operation_{i}",
                risk_level=RiskLevel.MEDIUM
            )
            requests.append(request)

        # Validate all requests are real
        for request in requests:
            TestDataValidator.validate_approval_request(request)

        # Action: Submit all requests asynchronously
        approval_tasks = [
            asyncio.create_task(approval_manager.request_approval(request))
            for request in requests
        ]

        await asyncio.sleep(0.1)  # Let all register

        # Verify: All requests are pending
        for request in requests:
            assert request.id in approval_manager.pending_requests

        # Action: Bulk approve all requests
        approval_ids = [req.id for req in requests]
        bulk_response = await approval_manager.bulk_respond_to_approvals(
            approval_ids=approval_ids,
            approved=True,
            approver_id="bulk_approver",
            reason="Bulk approved for testing"
        )

        # Wait for all approval tasks to complete
        approval_results = await asyncio.gather(*approval_tasks)

        # Assert: Bulk response is valid
        assert len(bulk_response.results) == 3
        assert all(r.status == ApprovalStatus.APPROVED for r in bulk_response.results)
        assert all(r.approver_id == "bulk_approver" for r in bulk_response.results)

        # Assert: Individual results are correct
        assert len(approval_results) == 3
        assert all(r.status == ApprovalStatus.APPROVED for r in approval_results)

        # Assert: All requests were cleaned up
        for request in requests:
            assert request.id not in approval_manager.pending_requests

    async def test_approval_permission_validation(self, approval_manager: ApprovalManager):
        """
        Test REAL permission validation for approvals.

        This tests actual authorization business logic.
        """
        # Setup: Create request with SPECIFIC allowed approvers
        request = await RealTestDataFactory.create_real_approval_request(
            tool_name="admin_only_operation",
            risk_level=RiskLevel.HIGH
        )
        request.allowed_approvers = ["admin_user", "security_admin"]

        # Action: Submit request
        approval_task = asyncio.create_task(
            approval_manager.request_approval(request)
        )

        await asyncio.sleep(0.1)

        # Action: Try to approve with UNAUTHORIZED user (should fail)
        with pytest.raises(Exception) as exc_info:  # Could be PermissionError or similar
            await approval_manager.respond_to_approval(
                approval_id=request.id,
                approved=True,
                approver_id="unauthorized_user",  # Not in allowed_approvers
                reason="Trying to approve without permission"
            )

        # The request should still be pending (approval failed)
        assert request.id in approval_manager.pending_requests

        # Action: Approve with AUTHORIZED user (should succeed)
        response = await approval_manager.respond_to_approval(
            approval_id=request.id,
            approved=True,
            approver_id="admin_user",  # In allowed_approvers list
            reason="Authorized admin approval"
        )

        approval_result = await approval_task

        # Assert: Authorization logic worked
        assert response.status == ApprovalStatus.APPROVED
        assert response.approver_id == "admin_user"
        assert approval_result.approved is True

    async def test_approval_request_not_found_error(self, approval_manager: ApprovalManager):
        """
        Test REAL error handling for non-existent approval requests.

        This tests actual error conditions, not fake ones.
        """
        # Use a REAL UUID format but one that doesn't exist
        non_existent_id = f"real_but_missing_{int(time.time())}_{'a' * 8}"

        # Action: Try to respond to non-existent approval
        with pytest.raises(ApprovalNotFoundError) as exc_info:
            await approval_manager.respond_to_approval(
                approval_id=non_existent_id,
                approved=True,
                approver_id="test_approver",
                reason="Trying to approve non-existent request"
            )

        # Assert: Proper error with real ID
        assert non_existent_id in str(exc_info.value)
        assert "not found" in str(exc_info.value).lower()

    async def test_approval_auto_approve_after_success(self):
        """
        Test REAL auto-approval logic after successful executions.

        This tests actual auto-approval business rules.
        """
        # Setup: Manager with auto-approve after 2 successes
        manager = await RealTestDataFactory.create_approval_manager_with_config(
            timeout_seconds=60,
            auto_approve_after_success=2
        )

        tool_name = "auto_approve_test_tool"

        # First request: Should require manual approval
        request1 = await RealTestDataFactory.create_real_approval_request(
            tool_name=tool_name,
            risk_level=RiskLevel.LOW
        )

        approval_task1 = asyncio.create_task(manager.request_approval(request1))
        await asyncio.sleep(0.1)

        # Should be pending (not auto-approved yet)
        assert request1.id in manager.pending_requests

        # Manually approve first request
        await manager.respond_to_approval(request1.id, True, "admin", "First approval")
        result1 = await approval_task1
        assert result1.approved is True

        # Second request: Should still require manual approval
        request2 = await RealTestDataFactory.create_real_approval_request(
            tool_name=tool_name,
            risk_level=RiskLevel.LOW
        )

        approval_task2 = asyncio.create_task(manager.request_approval(request2))
        await asyncio.sleep(0.1)

        # Should be pending
        assert request2.id in manager.pending_requests

        # Manually approve second request
        await manager.respond_to_approval(request2.id, True, "admin", "Second approval")
        result2 = await approval_task2
        assert result2.approved is True

        # Third request: Should be AUTO-APPROVED (business logic test)
        request3 = await RealTestDataFactory.create_real_approval_request(
            tool_name=tool_name,
            risk_level=RiskLevel.LOW
        )

        # This should complete immediately with auto-approval
        result3 = await manager.request_approval(request3)

        # Assert: Was auto-approved
        assert result3.approved is True
        assert result3.status == ApprovalStatus.APPROVED
        assert "auto" in result3.reason.lower() or "automatic" in result3.reason.lower()

        # Should never have been added to pending (auto-approved immediately)
        assert request3.id not in manager.pending_requests

    async def test_approval_escalation_on_timeout(self):
        """
        Test REAL approval escalation when requests timeout.

        This tests actual escalation business logic.
        """
        # Setup: Manager with escalation enabled
        manager = await RealTestDataFactory.create_approval_manager_with_config(
            timeout_seconds=2,  # Short for testing
            auto_approve_after_success=0
        )
        manager.default_config = manager.default_config.model_copy(
            update={"escalate_on_timeout": True}
        )

        # Create request that will timeout
        request = await RealTestDataFactory.create_real_approval_request(
            tool_name="escalation_test",
            risk_level=RiskLevel.HIGH
        )

        # Track escalation calls
        escalated_requests = []

        async def mock_escalate(req_id: str):
            escalated_requests.append(req_id)

        # Inject escalation handler
        manager.escalate_timeout = mock_escalate

        # Action: Let request timeout (don't respond)
        with pytest.raises(ApprovalTimeoutError):
            await manager.request_approval(request)

        # Assert: Escalation occurred
        assert request.id in escalated_requests


class TestApprovalIntegrationWithAgents:
    """Test approval system integration with real agents and tools."""

    @pytest.fixture
    async def test_environment(self):
        """Set up complete test environment with real components."""
        env = await RealTestDataFactory.setup_complete_test_environment()
        yield env
        await RealTestDataFactory.cleanup_test_environment(env)

    async def test_agent_tool_execution_with_approval_workflow(self, test_environment):
        """
        Test COMPLETE workflow: Agent executes restricted tool → Approval → Tool completes.

        This is a REAL end-to-end integration test.
        """
        restricted_agent = test_environment["restricted_agent"]
        approval_manager = test_environment["approval_manager"]

        # Validate we have real test components
        TestDataValidator.validate_agent(restricted_agent)

        # Create a real test file to delete
        test_files = await RealTestDataFactory.create_test_files(count=1)
        test_file_path = test_files[0]
        assert os.path.exists(test_file_path)

        # Action: Agent attempts to execute restricted tool
        # This should create an approval request
        execution_task = asyncio.create_task(
            restricted_agent.call_tool("delete_file", {"file_path": test_file_path})
        )

        # Wait for approval request to be created
        await asyncio.sleep(0.5)

        # Assert: Approval request was created
        pending_requests = approval_manager.get_pending_requests()
        assert len(pending_requests) >= 1

        # Find our approval request
        approval_request = None
        for req in pending_requests:
            if req.tool_name == "delete_file" and test_file_path in str(req.arguments):
                approval_request = req
                break

        assert approval_request is not None, "Approval request not found"

        # Action: Approve the tool execution
        await approval_manager.respond_to_approval(
            approval_id=approval_request.id,
            approved=True,
            approver_id="test_admin",
            reason="Approved file deletion for testing"
        )

        # Action: Wait for tool execution to complete
        execution_result = await execution_task

        # Assert: Tool actually executed
        assert execution_result is not None
        assert "Deleted file" in str(execution_result) or "deleted" in str(execution_result).lower()

        # Assert: File was actually deleted (REAL business logic verification)
        assert not os.path.exists(test_file_path)

        # Clean up any remaining test files
        for file_path in test_files:
            if os.path.exists(file_path):
                os.remove(file_path)
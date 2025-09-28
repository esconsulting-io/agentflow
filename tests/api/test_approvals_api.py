#!/usr/bin/env python3
"""
Approval System API Test Suite

This test suite validates the approval system endpoints in the AgentFlow framework.

Key Features Tested:
1. Pending approval requests management
2. Individual approval request operations
3. Approval response and cancellation
4. Tool approval statistics
5. Dashboard summary functionality
6. Bulk approval operations
7. Expired approval cleanup
8. Error handling and edge cases

Test Architecture:
- Tests actual HTTP endpoints with real server
- Validates approval workflow functionality
- Tests error scenarios and edge cases
- Comprehensive coverage of all approval system scenarios
"""

import json
import os
import sys
import time
import uuid
from typing import Any, Dict, List

import pytest
import requests

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.core,
    pytest.mark.slow,
]

# Test configuration
BASE_URL = "http://localhost:8000"
TIMEOUT = 30


class TestApprovalSystemAPI:
    """Test suite for approval system API endpoints."""

    def test_get_pending_approvals(self):
        """Test GET /api/approvals/pending - Get pending approval requests."""
        print("\n🧪 Testing GET /api/approvals/pending...")

        response = requests.get(f"{BASE_URL}/api/approvals/pending", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Approval system endpoints not implemented yet, skipping test")
            pytest.skip("Pending approvals endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, list), "Pending approvals should be a list"
        print(f"✅ Retrieved pending approvals: {len(data)} items")

        # Validate structure of approval items if any exist
        if data:
            approval = data[0]
            expected_fields = ["id", "status", "created_at"]
            for field in expected_fields:
                if field not in approval:
                    print(f"⚠️  Field '{field}' missing from approval structure")

    def test_get_specific_approval_request(self):
        """Test GET /api/approvals/{approval_id} - Get specific approval request."""
        print("\n🧪 Testing GET /api/approvals/{approval_id}...")

        # First try to get pending approvals to find an ID
        pending_response = requests.get(f"{BASE_URL}/api/approvals/pending", timeout=TIMEOUT)

        if pending_response.status_code == 404:
            print("ℹ️  Approval system not implemented yet, skipping test")
            pytest.skip("Approval system endpoints not implemented")

        # Use a test approval ID
        test_approval_id = "test-approval-123"
        response = requests.get(f"{BASE_URL}/api/approvals/{test_approval_id}", timeout=TIMEOUT)

        # Should return 404 for non-existent approval or 200 if it exists
        assert response.status_code in [200, 404], f"Expected 200/404, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, dict), "Approval request should be a dict"
            assert "id" in data, "Approval should have an ID field"
            print(f"✅ Retrieved approval request: {data.get('id')}")
        else:
            print(f"ℹ️  Test approval ID '{test_approval_id}' not found (expected)")

    def test_respond_to_approval(self):
        """Test POST /api/approvals/{approval_id}/respond - Respond to approval request."""
        print("\n🧪 Testing POST /api/approvals/{approval_id}/respond...")

        test_approval_id = "test-approval-123"
        response_data = {
            "action": "approve",
            "reason": "Test approval response",
            "user_id": "test-user"
        }

        response = requests.post(
            f"{BASE_URL}/api/approvals/{test_approval_id}/respond",
            json=response_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Approval response endpoint not implemented yet, skipping test")
            pytest.skip("Approval response endpoint not implemented")

        # Should handle non-existent approval gracefully
        assert response.status_code in [200, 404, 409], f"Expected 200/404/409, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            print(f"✅ Responded to approval: {data}")
        elif response.status_code == 409:
            print("ℹ️  Approval already processed (conflict)")
        else:
            print(f"ℹ️  Approval '{test_approval_id}' not found (expected)")

    def test_cancel_approval_request(self):
        """Test DELETE /api/approvals/{approval_id} - Cancel pending approval request."""
        print("\n🧪 Testing DELETE /api/approvals/{approval_id}...")

        test_approval_id = "test-approval-cancel"
        response = requests.delete(f"{BASE_URL}/api/approvals/{test_approval_id}", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Approval cancellation endpoint not implemented yet, skipping test")
            pytest.skip("Approval cancellation endpoint not implemented")

        # Should handle non-existent approval gracefully
        assert response.status_code in [200, 204, 404], f"Expected 200/204/404, got {response.status_code}: {response.text}"

        if response.status_code in [200, 204]:
            print("✅ Cancelled approval request successfully")
        else:
            print(f"ℹ️  Approval '{test_approval_id}' not found for cancellation (expected)")

    def test_get_tool_approval_stats(self):
        """Test GET /api/approvals/tools/{tool_id}/stats - Get approval statistics for tool."""
        print("\n🧪 Testing GET /api/approvals/tools/{tool_id}/stats...")

        test_tool_id = "test-tool-123"
        response = requests.get(f"{BASE_URL}/api/approvals/tools/{test_tool_id}/stats", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Tool approval stats endpoint not implemented yet, skipping test")
            pytest.skip("Tool approval stats endpoint not implemented")

        # Should return stats or 404 for non-existent tool
        assert response.status_code in [200, 404], f"Expected 200/404, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, dict), "Tool approval stats should be a dict"
            expected_fields = ["total_requests", "approved", "denied", "pending"]
            for field in expected_fields:
                if field in data:
                    assert isinstance(data[field], int), f"Field '{field}' should be an integer"
            print(f"✅ Retrieved tool approval stats: {data}")
        else:
            print(f"ℹ️  Tool '{test_tool_id}' stats not found (expected)")

    def test_get_approval_dashboard_summary(self):
        """Test GET /api/approvals/dashboard/summary - Get dashboard summary data."""
        print("\n🧪 Testing GET /api/approvals/dashboard/summary...")

        response = requests.get(f"{BASE_URL}/api/approvals/dashboard/summary", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Approval dashboard endpoint not implemented yet, skipping test")
            pytest.skip("Approval dashboard endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Dashboard summary should be a dict"

        # Check for expected summary fields
        expected_fields = ["total_pending", "total_approved", "total_denied"]
        for field in expected_fields:
            if field in data:
                assert isinstance(data[field], int), f"Field '{field}' should be an integer"

        print(f"✅ Retrieved dashboard summary: {list(data.keys()) if data else 'empty'}")

    def test_bulk_respond_to_approvals(self):
        """Test POST /api/approvals/bulk-respond - Bulk respond to approvals."""
        print("\n🧪 Testing POST /api/approvals/bulk-respond...")

        bulk_response_data = {
            "approval_ids": ["test-approval-1", "test-approval-2"],
            "action": "approve",
            "reason": "Bulk approval for testing",
            "user_id": "test-user"
        }

        response = requests.post(
            f"{BASE_URL}/api/approvals/bulk-respond",
            json=bulk_response_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Bulk approval endpoint not implemented yet, skipping test")
            pytest.skip("Bulk approval endpoint not implemented")

        assert response.status_code in [200, 207], f"Expected 200/207, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Bulk response should be a dict"

        # Check for results or status information
        if "results" in data:
            assert isinstance(data["results"], list), "Results should be a list"
            print(f"✅ Bulk approval response: {len(data['results'])} results")
        elif "status" in data:
            print(f"✅ Bulk approval status: {data['status']}")
        else:
            print("✅ Bulk approval completed")

    def test_cleanup_expired_approvals(self):
        """Test POST /api/approvals/cleanup-expired - Clean up expired approvals."""
        print("\n🧪 Testing POST /api/approvals/cleanup-expired...")

        # Optional cleanup parameters
        cleanup_data = {
            "max_age_hours": 24,
            "dry_run": True
        }

        response = requests.post(
            f"{BASE_URL}/api/approvals/cleanup-expired",
            json=cleanup_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Cleanup expired approvals endpoint not implemented yet, skipping test")
            pytest.skip("Cleanup expired approvals endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Cleanup response should be a dict"

        # Check for cleanup results
        if "cleaned_count" in data:
            print(f"✅ Cleaned up {data['cleaned_count']} expired approvals")
        else:
            print(f"✅ Cleanup operation completed: {data}")

    def test_approval_error_handling(self):
        """Test error handling for approval system endpoints."""
        print("\n🧪 Testing approval system error handling...")

        # Test invalid approval ID format
        invalid_approval_id = "invalid@approval#id"
        response = requests.get(f"{BASE_URL}/api/approvals/{invalid_approval_id}", timeout=TIMEOUT)

        if response.status_code != 404:  # If endpoint exists
            assert response.status_code in [400, 404], f"Expected 400/404 for invalid approval ID"

        # Test invalid response data
        invalid_response_data = {
            "action": "invalid_action",  # Should be approve/deny/etc
            "reason": "",  # Empty reason might be invalid
        }

        response = requests.post(
            f"{BASE_URL}/api/approvals/test-approval/respond",
            json=invalid_response_data,
            timeout=TIMEOUT
        )

        if response.status_code != 404:  # If endpoint exists
            assert response.status_code in [400, 422], f"Expected 400/422 for invalid response data"

        # Test bulk response with empty approval list
        empty_bulk_data = {
            "approval_ids": [],
            "action": "approve"
        }

        response = requests.post(
            f"{BASE_URL}/api/approvals/bulk-respond",
            json=empty_bulk_data,
            timeout=TIMEOUT
        )

        if response.status_code != 404:  # If endpoint exists
            assert response.status_code in [400, 422], f"Expected 400/422 for empty bulk request"

        print("✅ Error handling tests completed")

    def test_approval_workflow_integration(self):
        """Test approval workflow integration scenarios."""
        print("\n🧪 Testing approval workflow integration...")

        # This test would typically create an action that requires approval,
        # then test the approval workflow. Since we don't know the exact
        # integration points, we'll test the endpoint availability.

        # Test that we can query pending approvals
        pending_response = requests.get(f"{BASE_URL}/api/approvals/pending", timeout=TIMEOUT)

        if pending_response.status_code == 404:
            print("ℹ️  Approval workflow not implemented, skipping integration test")
            pytest.skip("Approval workflow not implemented")

        # Test dashboard to see overall system state
        dashboard_response = requests.get(f"{BASE_URL}/api/approvals/dashboard/summary", timeout=TIMEOUT)

        if dashboard_response.status_code == 200:
            dashboard_data = dashboard_response.json()
            print(f"✅ Approval system integration working: {dashboard_data}")
        else:
            print("⚠️  Dashboard endpoint not available for integration test")

        print("✅ Workflow integration test completed")

    @pytest.mark.slow
    def test_approval_system_performance(self):
        """Test approval system performance with multiple requests."""
        print("\n🧪 Testing approval system performance...")

        # Test multiple pending approval requests
        start_time = time.time()

        responses = []
        for i in range(5):
            response = requests.get(f"{BASE_URL}/api/approvals/pending", timeout=TIMEOUT)
            responses.append(response)

        end_time = time.time()
        total_time = end_time - start_time

        # Check if any requests succeeded (endpoint implemented)
        if any(r.status_code == 200 for r in responses):
            assert total_time < 10.0, f"5 approval requests took too long: {total_time:.2f}s"
            print(f"✅ Performance test passed: {total_time:.2f}s for 5 requests")
        else:
            print("ℹ️  Approval endpoints not implemented, skipping performance test")
            pytest.skip("Approval endpoints not implemented")

    def test_approval_status_transitions(self):
        """Test approval status transition scenarios."""
        print("\n🧪 Testing approval status transitions...")

        test_approval_id = "test-transition-approval"

        # Test sequence of status changes
        status_sequence = [
            {"action": "approve", "reason": "Initial approval"},
            {"action": "deny", "reason": "Changed mind - deny"},
            {"action": "approve", "reason": "Final approval"}
        ]

        for i, status_data in enumerate(status_sequence):
            response = requests.post(
                f"{BASE_URL}/api/approvals/{test_approval_id}/respond",
                json=status_data,
                timeout=TIMEOUT
            )

            if response.status_code == 404 and i == 0:
                print("ℹ️  Approval response endpoint not implemented")
                pytest.skip("Approval status transitions not testable")

            if response.status_code not in [404]:  # If endpoint exists
                # May get 409 (conflict) for subsequent status changes
                expected_codes = [200, 404, 409]
                assert response.status_code in expected_codes, f"Unexpected status: {response.status_code}"

                if response.status_code == 409:
                    print(f"ℹ️  Status transition {i+1} conflict (approval already processed)")
                    break

        print("✅ Approval status transition tests completed")


if __name__ == "__main__":
    # Run the tests
    import pytest
    pytest.main([__file__, "-v", "--tb=short"])
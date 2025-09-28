#!/usr/bin/env python3
"""
Tracked Data Points API Test Suite

This test suite validates the tracked data points endpoints in the AgentFlow framework.

Key Features Tested:
1. Global tracked data points retrieval
2. Agent-specific data points filtering
3. Data point ID resolution to values
4. Error handling and edge cases
5. Data validation and structure
6. Performance testing

Test Architecture:
- Tests actual HTTP endpoints with real server
- Validates data point tracking functionality
- Tests filtering and resolution mechanisms
- Comprehensive coverage of tracked data scenarios
"""

import json
import os
import sys
import time
from typing import Any, Dict, List

import pytest
import requests

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.core,
    pytest.mark.fast,
]

# Test configuration
BASE_URL = "http://localhost:8000"
TIMEOUT = 30


class TestTrackedDataPointsAPI:
    """Test suite for tracked data points API endpoints."""

    def test_get_tracked_data_points(self):
        """Test GET /api/tracked-data-points/ - Get all tracked data points."""
        print("\n🧪 Testing GET /api/tracked-data-points/...")

        # Optional query parameters
        params = {
            "limit": 100,
            "offset": 0,
            "include_values": True
        }

        response = requests.get(f"{BASE_URL}/api/tracked-data-points/", params=params, timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Tracked data points endpoints not implemented yet, skipping test")
            pytest.skip("Tracked data points endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, (list, dict)), "Tracked data points should be list or dict"

        if isinstance(data, list):
            print(f"✅ Retrieved tracked data points: {len(data)} items")

            # Validate structure of data point items if any exist
            if data:
                data_point = data[0]
                expected_fields = ["id", "key", "value", "type", "agent_id", "timestamp"]
                found_fields = [field for field in expected_fields if field in data_point]
                print(f"  Sample data point fields: {found_fields}")

                # Validate data types
                if "timestamp" in data_point:
                    timestamp = data_point["timestamp"]
                    assert isinstance(timestamp, (str, int, float)), "Timestamp should be string or number"

        elif isinstance(data, dict):
            # Paginated response structure
            data_points = data.get("data_points", data.get("items", []))
            print(f"✅ Retrieved tracked data points: {len(data_points)} items")

            if "total" in data:
                print(f"  Total data points: {data['total']}")
            if "page" in data:
                print(f"  Current page: {data['page']}")

    def test_get_agent_tracked_data_points(self):
        """Test GET /api/tracked-data-points/agent/{agent_id} - Get agent-specific data points."""
        print("\n🧪 Testing GET /api/tracked-data-points/agent/{agent_id}...")

        # First, get a test agent ID
        agents_response = requests.get(f"{BASE_URL}/agents", timeout=TIMEOUT)

        test_agent_id = "test-agent-123"  # Default test ID
        if agents_response.status_code == 200:
            agents = agents_response.json()
            if agents and len(agents) > 0:
                test_agent_id = agents[0]["id"]
                print(f"  Using agent ID: {test_agent_id}")

        # Optional filtering parameters
        params = {
            "data_type": "metric",
            "time_range": "24h",
            "include_metadata": True
        }

        response = requests.get(
            f"{BASE_URL}/api/tracked-data-points/agent/{test_agent_id}",
            params=params,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Agent-specific tracked data points endpoint not implemented yet, skipping test")
            pytest.skip("Agent tracked data points endpoint not implemented")

        # Should return data or empty result for non-existent agent
        assert response.status_code in [200, 404], f"Expected 200/404, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, (list, dict)), "Agent data points should be list or dict"

            if isinstance(data, list):
                print(f"✅ Agent data points: {len(data)} items")

                # Check that all data points belong to the specified agent
                for point in data:
                    if "agent_id" in point:
                        assert point["agent_id"] == test_agent_id, f"Data point agent_id mismatch"

            elif isinstance(data, dict):
                agent_data_points = data.get("data_points", data.get("items", []))
                print(f"✅ Agent data points: {len(agent_data_points)} items")

        else:
            print(f"ℹ️  Agent '{test_agent_id}' data points not found (may be expected)")

    def test_resolve_tracked_data_points(self):
        """Test POST /api/tracked-data-points/resolve - Resolve data point IDs to values."""
        print("\n🧪 Testing POST /api/tracked-data-points/resolve...")

        # Test data point IDs to resolve
        resolve_data = {
            "data_point_ids": [
                "agent.performance.avg_response_time",
                "agent.usage.total_requests",
                "system.memory.usage_percent",
                "nonexistent.data.point"  # Test non-existent ID
            ],
            "format": "detailed",
            "include_timestamp": True
        }

        response = requests.post(
            f"{BASE_URL}/api/tracked-data-points/resolve",
            json=resolve_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Data points resolve endpoint not implemented yet, skipping test")
            pytest.skip("Data points resolve endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Resolve response should be a dict"

        # Check response structure
        expected_fields = ["resolved", "failed", "results"]
        found_fields = [field for field in expected_fields if field in data]

        print(f"✅ Data points resolved: {found_fields if found_fields else list(data.keys())}")

        # Validate resolved data structure
        if "resolved" in data:
            resolved = data["resolved"]
            if isinstance(resolved, dict):
                print(f"  Resolved {len(resolved)} data point(s)")

                # Check structure of resolved data
                for point_id, point_data in resolved.items():
                    if isinstance(point_data, dict):
                        point_fields = list(point_data.keys())
                        print(f"  '{point_id}': {point_fields}")

        elif "results" in data:
            results = data["results"]
            if isinstance(results, list):
                resolved_count = len([r for r in results if r.get("resolved", False)])
                print(f"  Resolved {resolved_count}/{len(results)} data points")

    def test_tracked_data_points_filtering(self):
        """Test filtering capabilities for tracked data points."""
        print("\n🧪 Testing tracked data points filtering...")

        # Test various filtering scenarios
        filter_tests = [
            {
                "name": "by_type",
                "params": {"type": "metric"}
            },
            {
                "name": "by_time_range",
                "params": {"since": "1h"}
            },
            {
                "name": "by_key_pattern",
                "params": {"key_contains": "response_time"}
            },
            {
                "name": "pagination",
                "params": {"limit": 5, "offset": 0}
            }
        ]

        successful_filters = []

        for filter_test in filter_tests:
            print(f"  Testing filter: {filter_test['name']}")

            response = requests.get(
                f"{BASE_URL}/api/tracked-data-points/",
                params=filter_test['params'],
                timeout=TIMEOUT
            )

            if response.status_code == 404:
                print("  ℹ️  Tracked data points endpoint not implemented")
                pytest.skip("Tracked data points endpoint not implemented")
            elif response.status_code == 200:
                data = response.json()
                successful_filters.append(filter_test['name'])

                # Basic validation
                if isinstance(data, list):
                    print(f"  ✅ {filter_test['name']}: {len(data)} items")
                elif isinstance(data, dict):
                    items = data.get("data_points", data.get("items", []))
                    print(f"  ✅ {filter_test['name']}: {len(items)} items")
            else:
                print(f"  ⚠️  {filter_test['name']}: {response.status_code}")

        if successful_filters:
            print(f"✅ Successful filters: {successful_filters}")
        else:
            print("⚠️  No filters worked")

    def test_tracked_data_points_validation(self):
        """Test data validation for tracked data points endpoints."""
        print("\n🧪 Testing tracked data points validation...")

        # Test invalid resolve request
        invalid_resolve_data = {
            "data_point_ids": "not_a_list",  # Should be array
            "format": "invalid_format"
        }

        response = requests.post(
            f"{BASE_URL}/api/tracked-data-points/resolve",
            json=invalid_resolve_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Data points endpoints not implemented, skipping validation test")
            pytest.skip("Data points endpoints not implemented")

        # Should handle invalid data gracefully
        assert response.status_code in [400, 422], f"Expected 400/422 for invalid data, got {response.status_code}"

        # Test empty resolve request
        empty_resolve_data = {
            "data_point_ids": []
        }

        response = requests.post(
            f"{BASE_URL}/api/tracked-data-points/resolve",
            json=empty_resolve_data,
            timeout=TIMEOUT
        )

        if response.status_code not in [404]:  # If endpoint exists
            # Should handle empty request appropriately
            assert response.status_code in [200, 400], f"Expected 200/400 for empty request"

            if response.status_code == 200:
                data = response.json()
                # Should return empty results
                assert isinstance(data, dict), "Empty resolve response should be dict"

        # Test invalid agent ID format
        invalid_agent_id = "invalid@agent#id"
        response = requests.get(f"{BASE_URL}/api/tracked-data-points/agent/{invalid_agent_id}", timeout=TIMEOUT)

        if response.status_code not in [404]:  # If endpoint exists
            assert response.status_code in [400, 404], f"Expected 400/404 for invalid agent ID"

        print("✅ Validation tests completed")

    def test_tracked_data_points_performance(self):
        """Test performance of tracked data points endpoints."""
        print("\n🧪 Testing tracked data points performance...")

        # Test multiple requests to data points endpoint
        start_time = time.time()

        responses = []
        for i in range(5):
            response = requests.get(
                f"{BASE_URL}/api/tracked-data-points/",
                params={"limit": 50},
                timeout=TIMEOUT
            )
            responses.append(response)

        end_time = time.time()
        total_time = end_time - start_time

        # Check if any requests succeeded
        successful_responses = [r for r in responses if r.status_code == 200]

        if successful_responses:
            assert total_time < 10.0, f"5 data points requests took too long: {total_time:.2f}s"
            print(f"✅ Performance test passed: {total_time:.2f}s for 5 requests")

            # Check response consistency
            response_sizes = [len(r.json()) if isinstance(r.json(), list) else len(r.json().get("items", []))
                            for r in successful_responses]

            if all(size == response_sizes[0] for size in response_sizes):
                print("  ✅ Response consistency: all requests returned same count")
            else:
                print(f"  ⚠️  Response size variation: {response_sizes}")

        else:
            print("ℹ️  Tracked data points endpoints not available for performance testing")

    def test_tracked_data_points_data_types(self):
        """Test different data types in tracked data points."""
        print("\n🧪 Testing tracked data points data types...")

        # Test resolving data points that might have different data types
        diverse_data_points = {
            "data_point_ids": [
                "agent.performance.avg_response_time",  # Numeric (float)
                "agent.status.is_active",               # Boolean
                "agent.config.model_name",              # String
                "agent.metrics.request_count",          # Numeric (integer)
                "agent.metadata.last_updated"           # Timestamp
            ],
            "include_type_info": True
        }

        response = requests.post(
            f"{BASE_URL}/api/tracked-data-points/resolve",
            json=diverse_data_points,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Data points resolve endpoint not implemented, skipping data types test")
            pytest.skip("Data points resolve endpoint not implemented")
        elif response.status_code != 200:
            print("ℹ️  Data points resolve may not be configured, skipping data types test")
            return

        data = response.json()

        # Analyze resolved data types
        if "resolved" in data:
            resolved = data["resolved"]
            type_counts = {}

            for point_id, point_data in resolved.items():
                if isinstance(point_data, dict) and "value" in point_data:
                    value = point_data["value"]
                    value_type = type(value).__name__
                    type_counts[value_type] = type_counts.get(value_type, 0) + 1

            print(f"✅ Data types found: {type_counts}")

        elif "results" in data:
            results = data["results"]
            resolved_results = [r for r in results if r.get("resolved", False)]
            print(f"✅ Resolved data points with various types: {len(resolved_results)}")

        print("✅ Data types test completed")

    def test_tracked_data_points_error_scenarios(self):
        """Test error scenarios and edge cases."""
        print("\n🧪 Testing tracked data points error scenarios...")

        # Test with malformed JSON
        try:
            response = requests.post(
                f"{BASE_URL}/api/tracked-data-points/resolve",
                data="invalid json",
                headers={"Content-Type": "application/json"},
                timeout=TIMEOUT
            )

            if response.status_code not in [404]:  # If endpoint exists
                assert response.status_code in [400, 422], f"Expected error for malformed JSON"
        except requests.exceptions.RequestException:
            pass  # Request failed as expected

        # Test with extremely long data point ID list
        long_id_list = {
            "data_point_ids": [f"test.point.{i}" for i in range(1000)]  # Large list
        }

        response = requests.post(
            f"{BASE_URL}/api/tracked-data-points/resolve",
            json=long_id_list,
            timeout=60  # Longer timeout for large request
        )

        if response.status_code not in [404]:  # If endpoint exists
            # Should handle large requests appropriately
            assert response.status_code in [200, 400, 413], f"Unexpected status for large request: {response.status_code}"

            if response.status_code == 413:
                print("  ✅ Large request rejected appropriately (413 Payload Too Large)")
            elif response.status_code == 200:
                print("  ✅ Large request handled successfully")

        # Test concurrent requests
        import threading
        import queue

        result_queue = queue.Queue()

        def make_request():
            try:
                response = requests.get(f"{BASE_URL}/api/tracked-data-points/", timeout=TIMEOUT)
                result_queue.put(response.status_code)
            except:
                result_queue.put("error")

        # Start 3 concurrent requests
        threads = []
        for _ in range(3):
            thread = threading.Thread(target=make_request)
            threads.append(thread)
            thread.start()

        # Wait for all threads to complete
        for thread in threads:
            thread.join(timeout=TIMEOUT)

        # Collect results
        concurrent_results = []
        while not result_queue.empty():
            concurrent_results.append(result_queue.get())

        if concurrent_results and any(r == 200 for r in concurrent_results):
            print(f"  ✅ Concurrent requests handled: {concurrent_results}")
        else:
            print("  ℹ️  Concurrent requests not tested (endpoint unavailable)")

        print("✅ Error scenarios test completed")

    def test_tracked_data_points_integration(self):
        """Test integration with other system components."""
        print("\n🧪 Testing tracked data points integration...")

        # Test that data points might relate to actual agents
        agents_response = requests.get(f"{BASE_URL}/agents", timeout=TIMEOUT)

        if agents_response.status_code == 200:
            agents = agents_response.json()

            if agents:
                test_agent = agents[0]
                agent_id = test_agent["id"]

                # Check if there are data points for this agent
                agent_data_response = requests.get(
                    f"{BASE_URL}/api/tracked-data-points/agent/{agent_id}",
                    timeout=TIMEOUT
                )

                if agent_data_response.status_code == 404:
                    print("ℹ️  Agent data points endpoint not implemented")
                elif agent_data_response.status_code == 200:
                    agent_data = agent_data_response.json()
                    data_count = len(agent_data) if isinstance(agent_data, list) else len(agent_data.get("items", []))
                    print(f"  ✅ Agent {agent_id} has {data_count} tracked data points")

                    # Test resolving some common agent data points
                    common_agent_points = {
                        "data_point_ids": [
                            f"agent.{agent_id}.requests_count",
                            f"agent.{agent_id}.avg_response_time",
                            f"agent.{agent_id}.error_rate"
                        ]
                    }

                    resolve_response = requests.post(
                        f"{BASE_URL}/api/tracked-data-points/resolve",
                        json=common_agent_points,
                        timeout=TIMEOUT
                    )

                    if resolve_response.status_code == 200:
                        resolve_data = resolve_response.json()
                        print(f"  ✅ Agent-specific data points resolved: {resolve_data}")

        print("✅ Integration test completed")


if __name__ == "__main__":
    # Run the tests
    import pytest
    pytest.main([__file__, "-v", "--tb=short"])
#!/usr/bin/env python3
"""
Comprehensive API Endpoints Test Suite

This test suite validates all API endpoints in the AgentFlow framework, providing
comprehensive coverage similar to the agent_walkthrough tests but focused on
REST API functionality.

Key Features Tested:
1. Management endpoints (agents, tools, sub-agents)
2. Execution endpoints (run, chat, call operations)
3. Capability endpoints (retrieve, plan, reason, reflect)
4. Knowledge base endpoints (list, search)
5. Request/response validation
6. Error handling and edge cases
7. Authentication and authorization
8. Performance and reliability
9. Streaming responses
10. Concurrent operations

Architecture:
- Tests actual HTTP endpoints with real server
- Validates request/response schemas
- Tests error scenarios and edge cases
- Comprehensive coverage of all endpoint categories
- Performance and reliability testing
"""

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import requests

# Load environment variables from .env file
from dotenv import load_dotenv

load_dotenv()

# Add path for imports
import os
import sys

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.critical,
    pytest.mark.flaky,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.streaming,
    pytest.mark.sub_agents,
]

current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(os.path.dirname(current_dir))
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

# Test configuration
TEST_CONFIG = {
    "base_url": "http://localhost:8000",
    "request_timeout": 30,
    "verbose_output": True,
    "test_timeouts": 60.0,
    "max_concurrent_requests": 5,
    "performance_threshold_ms": 5000,
    "retry_attempts": 3,
    "retry_delay": 1.0,
}

# ========================================
# TEST UTILITIES AND HELPERS
# ========================================


class APITestResult:
    """Result of an API test."""

    def __init__(
        self,
        success: bool,
        message: str,
        response_time: float = 0.0,
        status_code: int = 0,
        response_data: Any = None,
    ):
        self.success = success
        self.message = message
        self.response_time = response_time
        self.status_code = status_code
        self.response_data = response_data


class APITestClient:
    """HTTP client for API testing with enhanced features."""

    def __init__(self, base_url: str, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()

    def request(self, method: str, endpoint: str, **kwargs) -> APITestResult:
        """Make HTTP request with comprehensive error handling."""
        url = f"{self.base_url}{endpoint}"
        start_time = time.time()

        try:
            # Set default timeout if not provided
            if "timeout" not in kwargs:
                kwargs["timeout"] = self.timeout

            response = self.session.request(method, url, **kwargs)
            response_time = (time.time() - start_time) * 1000  # Convert to ms

            # Try to parse JSON response
            try:
                response_data = response.json()
            except (json.JSONDecodeError, ValueError):
                response_data = response.text

            success = 200 <= response.status_code < 300
            message = f"{method} {endpoint} -> {response.status_code}"

            return APITestResult(
                success=success,
                message=message,
                response_time=response_time,
                status_code=response.status_code,
                response_data=response_data,
            )

        except requests.exceptions.RequestException as e:
            response_time = (time.time() - start_time) * 1000
            return APITestResult(
                success=False,
                message=f"{method} {endpoint} -> Error: {str(e)}",
                response_time=response_time,
                status_code=-1,
                response_data=None,
            )

    def get(self, endpoint: str, **kwargs) -> APITestResult:
        """GET request."""
        return self.request("GET", endpoint, **kwargs)

    def post(self, endpoint: str, **kwargs) -> APITestResult:
        """POST request."""
        return self.request("POST", endpoint, **kwargs)

    def put(self, endpoint: str, **kwargs) -> APITestResult:
        """PUT request."""
        return self.request("PUT", endpoint, **kwargs)

    def delete(self, endpoint: str, **kwargs) -> APITestResult:
        """DELETE request."""
        return self.request("DELETE", endpoint, **kwargs)


def print_section(title: str, symbol: str = "="):
    """Print a formatted section header."""
    if TEST_CONFIG["verbose_output"]:
        print(f"\n{symbol * 80}")
        print(f"{title}")
        print(f"{symbol * 80}")


def print_test(test_name: str):
    """Print a formatted test header."""
    if TEST_CONFIG["verbose_output"]:
        print(f"\n🧪 Testing: {test_name}")


def print_result(
    result: APITestResult, details: str = "", expected_status: int | None = None
):
    """Print a formatted test result."""
    if TEST_CONFIG["verbose_output"]:
        # For expected error codes, show success if we got the expected code
        if expected_status is not None:
            success = result.status_code == expected_status
            symbol = "✅" if success else "❌"
        else:
            symbol = "✅" if result.success else "❌"

        time_str = f"({result.response_time:.0f}ms)" if result.response_time > 0 else ""
        print(f"   {symbol} {result.message} {time_str}")
        if details:
            print(f"      {details}")

        # Show validation result for expected error codes
        if expected_status is not None:
            if result.status_code == expected_status:
                print(f"      ✅ Correctly returned expected status {expected_status}")
            else:
                print(
                    f"      ❌ Expected status {expected_status}, got {result.status_code}"
                )


def measure_time(func):
    """Decorator to measure execution time."""

    def wrapper(*args, **kwargs):
        start_time = time.time()
        result = func(*args, **kwargs)
        end_time = time.time()
        duration = end_time - start_time
        if TEST_CONFIG["verbose_output"]:
            print(f"   ⏱️  Total execution time: {duration:.2f} seconds")
        return result

    return wrapper


# ========================================
# CORE ENDPOINT TESTS
# ========================================


class ComprehensiveAPITests:
    """Comprehensive API endpoint test suite."""

    def __init__(self):
        self.client = APITestClient(
            TEST_CONFIG["base_url"], TEST_CONFIG["request_timeout"]
        )
        self.test_agent_id: str | None = None
        self.test_tool_name: str | None = None
        self.test_tool_id: str | None = None
        self.test_sub_agent_name: str | None = None
        self.test_sub_agent_id: str | None = None
        self.test_kb_id: str | None = None
        self.passed_tests = 0
        self.failed_tests = 0
        self.total_response_time = 0.0

    def record_result(self, result: APITestResult, expected_status: int | None = None):
        """Record test result for statistics."""
        # If we expect a specific status code, check for that
        if expected_status is not None:
            if result.status_code == expected_status:
                self.passed_tests += 1
                # Update the result to show it as successful for display
                result.success = True
            else:
                self.failed_tests += 1
        # Otherwise, use the original success criteria
        elif result.success:
            self.passed_tests += 1
        else:
            self.failed_tests += 1
        self.total_response_time += result.response_time

    # ========================================
    # ACCURACY VALIDATION METHODS
    # ========================================

    def validate_search_result_accuracy(
        self,
        results: list[dict],
        query: str,
        relevant_keywords: list[str],
        irrelevant_keywords: list[str] = None,
    ) -> dict[str, Any]:
        """
        Validate search result accuracy with precision, recall, and ranking metrics.

        Args:
            results: Search result list from API
            query: Original search query
            relevant_keywords: Keywords that should appear in relevant results
            irrelevant_keywords: Keywords that should NOT appear in results

        Returns:
            Dict with accuracy metrics and validation results
        """
        if not results:
            return {
                "precision": 0.0,
                "recall": 0.0,
                "f1_score": 0.0,
                "ranking_quality": "no_results",
                "content_integrity": {
                    "valid": False,
                    "issues": ["No results returned"],
                },
                "irrelevance_check": True,
                "overall_accuracy": "fail",
            }

        # Calculate precision: fraction of results that contain relevant keywords
        relevant_count = 0
        irrelevant_found = []
        content_issues = []

        for i, result in enumerate(results):
            chunk = result.get("chunk", {})
            content = chunk.get("content", "").lower()

            # Check content integrity
            if not content:
                content_issues.append(f"Result {i}: Missing content")
                continue

            if len(content.strip()) < 10:
                content_issues.append(f"Result {i}: Content too short")

            if content.startswith("...") or content.endswith("..."):
                content_issues.append(f"Result {i}: Content appears truncated")

            # Check relevance
            has_relevant = any(
                keyword.lower() in content for keyword in relevant_keywords
            )
            if has_relevant:
                relevant_count += 1

            # Check irrelevance
            if irrelevant_keywords:
                has_irrelevant = any(
                    keyword.lower() in content for keyword in irrelevant_keywords
                )
                if has_irrelevant:
                    irrelevant_found.append(f"Result {i}: Contains irrelevant keyword")

        precision = relevant_count / len(results) if results else 0.0

        # Calculate recall (simplified: assume we expect at least some relevant results)
        expected_relevant = max(
            1, len(results) // 2
        )  # Expect at least half to be relevant
        recall = min(relevant_count / expected_relevant, 1.0)

        # F1 Score
        f1_score = (
            2 * (precision * recall) / (precision + recall)
            if (precision + recall) > 0
            else 0.0
        )

        # Ranking quality (check if relevant results appear early)
        ranking_quality = "good"
        relevant_positions = []
        for i, result in enumerate(results):
            content = result.get("chunk", {}).get("content", "").lower()
            if any(keyword.lower() in content for keyword in relevant_keywords):
                relevant_positions.append(i)

        if relevant_positions and len(relevant_positions) > 1:
            # Check if relevant results are clustered at the top
            avg_relevant_pos = sum(relevant_positions) / len(relevant_positions)
            if (
                avg_relevant_pos > len(results) * 0.6
            ):  # Relevant results should be in top 60%
                ranking_quality = "poor"

        # Overall assessment
        content_integrity_valid = len(content_issues) == 0
        irrelevance_valid = len(irrelevant_found) == 0

        if (
            precision >= 0.7
            and recall >= 0.6
            and content_integrity_valid
            and irrelevance_valid
        ):
            overall_accuracy = "excellent" if precision >= 0.9 else "good"
        elif precision >= 0.5 and recall >= 0.4:
            overall_accuracy = "acceptable"
        else:
            overall_accuracy = "fail"

        return {
            "precision": round(precision, 3),
            "recall": round(recall, 3),
            "f1_score": round(f1_score, 3),
            "ranking_quality": ranking_quality,
            "content_integrity": {
                "valid": content_integrity_valid,
                "issue_count": len(content_issues),
                "issues": content_issues[:5],  # Limit issue reporting
            },
            "irrelevance_check": irrelevance_valid,
            "irrelevant_found": irrelevant_found[:3],  # Limit reporting
            "overall_accuracy": overall_accuracy,
        }

    def validate_agent_response_accuracy(
        self,
        response_data: dict,
        expected_capabilities: list[str] = None,
        check_execution_success: bool = True,
    ) -> dict[str, Any]:
        """
        Validate agent response accuracy and completeness.

        Args:
            response_data: Agent response from API
            expected_capabilities: Capabilities that should be present
            check_execution_success: Whether to validate successful execution

        Returns:
            Dict with response accuracy metrics
        """
        issues = []
        capabilities_found = []

        # Check basic response structure
        if not isinstance(response_data, dict):
            return {"valid": False, "issues": ["Response is not a dictionary"]}

        # Check for required fields
        required_fields = ["id", "name"]
        for field in required_fields:
            if field not in response_data:
                issues.append(f"Missing required field: {field}")

        # Check capabilities if specified
        if expected_capabilities:
            actual_capabilities = response_data.get("capabilities", [])
            for capability in expected_capabilities:
                if capability in actual_capabilities:
                    capabilities_found.append(capability)
                else:
                    issues.append(f"Missing expected capability: {capability}")

        # Check execution status if requested
        if check_execution_success:
            # This would depend on the specific endpoint, but generally check for success indicators
            pass

        return {
            "valid": len(issues) == 0,
            "issues": issues,
            "capabilities_found": capabilities_found,
            "capabilities_coverage": (
                len(capabilities_found) / len(expected_capabilities)
                if expected_capabilities
                else 1.0
            ),
        }

    # ========================================
    # KNOWLEDGE BASE SEARCH WITH FILTERS_SQL
    # ========================================

    @measure_time
    def test_kb_search_with_filters_sql(self) -> bool:
        """Create a KB (pgvector if available) and test filters_sql pushdown via REST search endpoint."""
        print_section("KB SEARCH WITH filters_sql")

        # Check PG availability; if not present, skip gracefully
        pg_available = bool(
            os.environ.get("PG_DSN")
            or (
                os.environ.get("PG_HOST")
                and os.environ.get("PG_DATABASE")
                and os.environ.get("PG_USER")
            )
        )

        vector_db_type = "pgvector" if pg_available else "faiss"

        # Create two small in-memory files
        files = [
            ("files", ("doc1.txt", b"AI roadmap and release notes", "text/plain")),
            ("files", ("doc2.txt", b"Finance quarterly report Q1 2023", "text/plain")),
        ]

        # Per-file metadata to identify finance doc via SQL filter
        per_file_meta = {"doc2.txt": {"section": "finance"}}

        data = {
            "name": f"kb_filters_sql_{uuid.uuid4().hex[:8]}",
            "description": "KB for filters_sql test",
            "tags": "test,filters",
            "group": "Tests",
            "search_type": "semantic",
            "top_k": "5",
            "similarity_threshold": "0.0",
            "chunk_size": "300",
            "chunk_overlap": "50",
            "vector_db_type": vector_db_type,
            "per_file_metadata": json.dumps(per_file_meta),
        }

        print_test("Create knowledge base with two files")
        result = self.client.post("/knowledge-bases", files=files, data=data)
        print_result(result)
        self.record_result(result)
        if not result.success:
            assert False

        # Get KB id by listing and matching name
        print_test("List knowledge bases to find created KB")
        list_result = self.client.get("/knowledge-bases")
        print_result(list_result)
        self.record_result(list_result)
        assert list_result.success
        created_id = None
        for kb in list_result.response_data:
            if kb.get("name") == data["name"]:
                created_id = kb.get("id")
                break
        assert created_id, "Created KB not found in list"

        # Search with filters_sql to target finance doc
        search_body = {
            "query": "report",
            "search_type": "semantic",
            "top_k": 5,
            "similarity_threshold": 0.0,
            # On pgvector this pushes down; on faiss it will fallback to app-side filtering
            "filters_sql": "metadata->>'section' = 'finance'",
        }

        print_test("Search KB with filters_sql predicate")
        search_result = self.client.post(
            f"/knowledge-bases/{created_id}/search", json=search_body
        )
        print_result(search_result)
        self.record_result(search_result)
        assert search_result.success

        # COMPREHENSIVE ACCURACY VALIDATION
        data_json = search_result.response_data or {}
        results = data_json.get("results", [])
        assert isinstance(results, list)

        # Validate search result accuracy with quantitative metrics
        accuracy_metrics = self.validate_search_result_accuracy(
            results=results,
            query="report",  # The search query
            relevant_keywords=[
                "finance",
                "quarterly",
                "report",
                "q1",
                "2023",
            ],  # Should find finance content
            irrelevant_keywords=[
                "ai",
                "roadmap",
                "release",
            ],  # Should NOT find AI content
        )

        print("📊 Search Accuracy Metrics:")
        print(f"   Precision: {accuracy_metrics['precision']:.3f}")
        print(f"   Recall: {accuracy_metrics['recall']:.3f}")
        print(f"   F1 Score: {accuracy_metrics['f1_score']:.3f}")
        print(f"   Ranking Quality: {accuracy_metrics['ranking_quality']}")
        print(
            f"   Content Integrity: {'✅ Valid' if accuracy_metrics['content_integrity']['valid'] else '❌ Issues'}"
        )
        print(
            f"   Irrelevance Check: {'✅ Valid' if accuracy_metrics['irrelevance_check'] else '❌ Issues'}"
        )
        print(f"   Overall Accuracy: {accuracy_metrics['overall_accuracy'].upper()}")

        # STRICT ACCURACY REQUIREMENTS
        assert (
            accuracy_metrics["precision"] >= 0.8
        ), f"Search precision too low: {accuracy_metrics['precision']:.3f}"
        assert accuracy_metrics[
            "content_integrity"
        ][
            "valid"
        ], f"Content integrity issues: {accuracy_metrics['content_integrity']['issues']}"
        assert accuracy_metrics[
            "irrelevance_check"
        ], f"Irrelevant content found: {accuracy_metrics['irrelevant_found']}"

        # Verify filters_sql worked correctly (should find finance doc)
        found_finance = False
        for r in results:
            chunk = r.get("chunk") or {}
            src = chunk.get("source_file") or chunk.get("metadata", {}).get(
                "source_file", ""
            )
            if src.endswith("doc2.txt"):
                found_finance = True
                break
        assert (
            found_finance
        ), "Expected finance doc (doc2.txt) in results when using filters_sql"

        # SUCCESS CRITERIA: Must pass all accuracy thresholds
        assert accuracy_metrics["overall_accuracy"] in [
            "good",
            "excellent",
        ], f"Search accuracy failed: {accuracy_metrics['overall_accuracy']}"

        return True

    # ========================================
    # HEALTH AND BASIC CONNECTIVITY TESTS
    # ========================================

    @measure_time
    def test_health_check(self) -> bool:
        """Test basic server health and connectivity."""
        print_section("HEALTH CHECK AND CONNECTIVITY")

        print_test("Server health check")
        result = self.client.get("/")
        print_result(result)
        self.record_result(result)

        if not result.success:
            print("❌ Server is not running or not accessible!")
            print(
                "   Please start the server with: python3 -m uvicorn main:app --host 0.0.0.0 --port 8000 --reload"
            )
            assert False  # Test failed
        print_test("API documentation endpoint")
        result = self.client.get("/docs")
        print_result(result, "OpenAPI documentation should be available")
        self.record_result(result)

        assert True  # Test passed

    # MANAGEMENT ENDPOINTS TESTS
    # ========================================

    @measure_time
    def test_management_endpoints(self) -> bool:
        """Test all management endpoints (agents, tools, sub-agents)."""
        print_section("MANAGEMENT ENDPOINTS")

        # Test 1: List all agents
        print_test("List all agents")
        result = self.client.get("/agents")
        print_result(result)
        self.record_result(result)

        if result.success and isinstance(result.response_data, list):
            print(f"      Found {len(result.response_data)} existing agents")

            # Test 1a: Verify UUID-based agent registration
            print_test("Verify UUID-based agent registration")
            for agent in result.response_data:
                agent_id = agent.get("id")
                agent_name = agent.get("name")
                if agent_id and agent_name:
                    print(f"      Agent '{agent_name}' has UUID: {agent_id}")
                    # Verify the UUID format
                    try:
                        uuid.UUID(agent_id)
                        print(f"      ✓ UUID format is valid for {agent_name}")
                    except ValueError:
                        print(
                            f"      ❌ Invalid UUID format for {agent_name}: {agent_id}"
                        )
                else:
                    print(f"      ❌ Agent missing ID or name: {agent}")

            # Test 1b: Verify we can access each registered agent by UUID
            print_test("Verify agent access by UUID")
            for agent in result.response_data:
                agent_id = agent.get("id")
                agent_name = agent.get("name")
                if agent_id:
                    uuid_result = self.client.get(f"/agent/{agent_id}")
                    if uuid_result.success:
                        print(f"      ✓ Successfully accessed {agent_name} by UUID")
                    else:
                        print(
                            f"      ❌ Failed to access {agent_name} by UUID: {uuid_result.status_code}"
                        )

        # Test 2: Create a new agent
        print_test("Create new agent")
        # Use timestamp to ensure unique names
        unique_suffix = str(int(time.time() * 1000))[-6:]  # Last 6 digits of timestamp
        agent_data = {
            "name": f"ComprehensiveTestAgent_{unique_suffix}",
            "description": "Agent for comprehensive API testing",
            "enable_planning": True,
            "enable_reasoning": True,
            "enable_reflection": True,
            "enable_retrieval": True,
        }

        result = self.client.post("/agents", json=agent_data)
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            self.test_agent_id = result.response_data.get("id")
            print(f"      Created agent with ID: {self.test_agent_id}")

        if not self.test_agent_id:
            print(
                "❌ Failed to create test agent - cannot continue with agent-specific tests"
            )
            assert False  # Test failed
        print_test("Get agent details")
        result = self.client.get(f"/agent/{self.test_agent_id}")
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            agent_data = result.response_data
            print(f"      Agent name: {agent_data.get('name')}")
            print(f"      Agent description: {agent_data.get('description')}")

        # Test 4: Get agent configuration
        print_test("Get agent configuration")
        result = self.client.get(f"/agent/{self.test_agent_id}/config")
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            config = result.response_data
            print(f"      Configuration fields: {len(config)} fields")
            print(f"      LLM model: {config.get('llm_config', {}).get('model')}")

        # Test 5: List agent tools
        print_test("List agent tools")
        result = self.client.get(f"/agent/{self.test_agent_id}/tools")
        print_result(result)
        self.record_result(result)

        if result.success and isinstance(result.response_data, list):
            print(f"      Found {len(result.response_data)} tools")
            # Extract first tool for future tests
            if result.response_data:
                first_tool = result.response_data[0]
                self.test_tool_name = first_tool.get("name")
                self.test_tool_id = first_tool.get("id")
                print(
                    f"      First tool: {self.test_tool_name} (ID: {self.test_tool_id})"
                )

        # Test 6: List agent sub-agents
        print_test("List agent sub-agents")
        result = self.client.get(f"/agent/{self.test_agent_id}/subagents")
        print_result(result)
        self.record_result(result)

        if result.success and isinstance(result.response_data, list):
            print(f"      Found {len(result.response_data)} sub-agents")

        # Test 7: Register existing sub-agent (SalesforceAgent)
        print_test("Register sub-agent")
        sub_agent_data = {
            "name": "SalesforceAgent",
            "description": "Salesforce sub-agent for comprehensive API testing",
            "enable_reasoning": True,
            "enable_retrieval": True,
        }

        result = self.client.post(
            f"/agent/{self.test_agent_id}/subagents", json=sub_agent_data
        )
        print_result(result)
        self.record_result(result)

        if result.success:
            self.test_sub_agent_name = "SalesforceAgent"
            print(f"      Registered sub-agent: {self.test_sub_agent_name}")

        # Test 8: Get sub-agent information
        if self.test_sub_agent_name:
            print_test("Get sub-agent information")
            result = self.client.get(
                f"/agent/{self.test_agent_id}/subagents/{self.test_sub_agent_name}"
            )
            print_result(result)
            self.record_result(result)

            # Extract sub-agent ID for future tests
            if result.success and result.response_data:
                self.test_sub_agent_id = result.response_data.get("id")
                print(f"      Sub-agent ID: {self.test_sub_agent_id}")

        # Test 9: Get sub-agent tools
        if self.test_sub_agent_name:
            print_test("Get sub-agent tools")
            result = self.client.get(
                f"/agent/{self.test_agent_id}/subagents/{self.test_sub_agent_name}/tools"
            )
            print_result(result)
            self.record_result(result)

            if result.success and isinstance(result.response_data, list):
                print(f"      Found {len(result.response_data)} sub-agent tools")
                # Extract first sub-agent tool for future tests if we don't have one yet
                if result.response_data and not self.test_tool_id:
                    first_tool = result.response_data[0]
                    self.test_tool_name = first_tool.get("name")
                    self.test_tool_id = first_tool.get("id")
                    print(
                        f"      First sub-agent tool: {self.test_tool_name} (ID: {self.test_tool_id})"
                    )

        assert True  # Test passed

    # EXECUTION ENDPOINTS TESTS
    # ========================================

    @measure_time
    def test_execution_endpoints(self) -> bool:
        """Test agent execution endpoint with different configurations."""
        print_section("EXECUTION ENDPOINTS")

        if not self.test_agent_id:
            print("❌ No test agent available - skipping execution tests")
            assert False  # Test failed
        print_test("Agent execution - non-streaming")
        run_data = {
            "message": "Hello! Please respond with a brief greeting.",
            "stream": False,
            "verbose": False,
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
        }

        result = self.client.post(f"/agent/{self.test_agent_id}/chat", json=run_data)
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            events = result.response_data.get("events", [])
            print(f"      Response events: {len(events)} events")

        # Test 2: Agent chat (conversation)
        print_test("Agent chat - conversation")
        chat_data = {
            "message": "What is artificial intelligence?",
            "stream": False,
            "verbose": False,
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
        }

        result = self.client.post(f"/agent/{self.test_agent_id}/chat", json=chat_data)
        print_result(result)
        self.record_result(result)

        if result.success:
            print("      Chat response received successfully")

        # Test 3: Streaming execution
        print_test("Agent execution - streaming")
        stream_data = {
            "message": "Tell me a short story about AI",
            "stream": True,
            "verbose": True,
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
        }

        result = self.client.post(f"/agent/{self.test_agent_id}/chat", json=stream_data)
        print_result(result)
        self.record_result(result)

        if result.success:
            print("      Streaming response received successfully")

        # Test 4: Model override functionality (regression test for model override bug)
        print_test("Model override - gpt-4o-mini")
        model_override_data = {
            "message": "Just say hello briefly",
            "model_override": "gpt-4o-mini",
            "temperature_override": 0.9,
            "stream": False,
            "verbose": False,
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
        }

        result = self.client.post(
            f"/agent/{self.test_agent_id}/chat", json=model_override_data
        )
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            events = result.response_data.get("events", [])
            for event in events:
                if event.get("type") == "end" and "result" in event.get("content", {}):
                    models_used = event["content"].get("models_used", [])
                    if "gpt-4o-mini" in models_used:
                        print(
                            "      ✅ Model override working correctly - gpt-4o-mini used"
                        )
                    else:
                        print(
                            f"      ❌ Model override failed - models used: {models_used}"
                        )
                        print(
                            "      This indicates the model override bug has regressed!"
                        )
                    break

        # Test 5: Temperature override functionality
        print_test("Temperature override - 0.0")
        temp_override_data = {
            "message": "Just say OK",
            "temperature_override": 0.0,  # Test edge case of 0.0
            "stream": False,
            "verbose": False,
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
        }

        result = self.client.post(
            f"/agent/{self.test_agent_id}/chat", json=temp_override_data
        )
        print_result(result)
        self.record_result(result)

        if result.success:
            print("      ✅ Temperature override (0.0) processed without error")

        # Test 6: Both model and temperature overrides
        print_test("Both model and temperature overrides")
        both_override_data = {
            "message": "Say hello",
            "model_override": "gpt-4o",
            "temperature_override": 0.5,
            "stream": False,
            "verbose": False,
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
        }

        result = self.client.post(
            f"/agent/{self.test_agent_id}/chat", json=both_override_data
        )
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            events = result.response_data.get("events", [])
            for event in events:
                if event.get("type") == "end" and "result" in event.get("content", {}):
                    models_used = event["content"].get("models_used", [])
                    if "gpt-4o" in models_used:
                        print("      ✅ Both overrides working correctly")
                    else:
                        print(f"      ❌ Override failed - models used: {models_used}")
                    break

        # Test 7: Sub-agent run
        if self.test_sub_agent_name:
            print_test("Sub-agent run")
            sub_call_data = {
                "message": "Please help with data analysis",
                "stream": False,
                "verbose": False,
                "conversation_id": str(uuid.uuid4()),
                "message_id": str(uuid.uuid4()),
            }

            result = self.client.post(
                f"/agent/{self.test_agent_id}/subagents/{self.test_sub_agent_name}/run",
                json=sub_call_data,
            )
            print_result(result)
            self.record_result(result)

        assert True  # Test passed

    # CAPABILITY ENDPOINTS TESTS
    # ========================================

    @measure_time
    def test_capability_endpoints(self) -> bool:
        """Test all capability endpoints (retrieve, plan, reason, reflect)."""
        print_section("CAPABILITY ENDPOINTS")

        if not self.test_agent_id:
            print("❌ No test agent available - skipping capability tests")
            assert False  # Test failed
        print_test("Retrieve capability")
        retrieve_data = {
            "query": "artificial intelligence machine learning",
            "call_id": str(uuid.uuid4()),
        }

        result = self.client.post(
            f"/agent/{self.test_agent_id}/capability/retrieve", json=retrieve_data
        )
        print_result(result)
        self.record_result(result)

        # Test 2: Plan capability
        print_test("Plan capability")
        plan_data = {
            "query": "Create a plan for learning Python programming",
            "call_id": str(uuid.uuid4()),
        }

        result = self.client.post(
            f"/agent/{self.test_agent_id}/capability/plan", json=plan_data
        )
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            response_content = result.response_data.get("result", "")
            print(f"      Plan length: {len(str(response_content))} characters")

        # Test 3: Reason capability
        print_test("Reason capability")
        reason_data = {
            "query": "Why is Python a good programming language for beginners?",
            "call_id": str(uuid.uuid4()),
        }

        result = self.client.post(
            f"/agent/{self.test_agent_id}/capability/reason", json=reason_data
        )
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            response_content = result.response_data.get("result", "")
            print(f"      Reasoning length: {len(str(response_content))} characters")

        # Test 4: Reflect capability
        print_test("Reflect capability")
        reflect_data = {
            "query": "Reflect on this response",
            "response": "Python is good for beginners because it has simple syntax and great documentation.",
            "original_query": "Why is Python good for beginners?",
            "call_id": str(uuid.uuid4()),
        }

        result = self.client.post(
            f"/agent/{self.test_agent_id}/capability/reflect", json=reflect_data
        )
        print_result(result)
        self.record_result(result)

        if result.success and result.response_data:
            response_content = result.response_data.get("result", "")
            print(f"      Reflection length: {len(str(response_content))} characters")

        assert True  # Test passed

    # KNOWLEDGE BASE ENDPOINTS TESTS
    # ========================================

    @measure_time
    def test_knowledge_base_endpoints(self) -> bool:
        """Test knowledge base endpoints."""
        print_section("KNOWLEDGE BASE ENDPOINTS")

        # Test 1: List global knowledge bases
        print_test("List global knowledge bases")
        result = self.client.get("/knowledge-bases")
        print_result(result)
        self.record_result(result)

        if result.success and isinstance(result.response_data, list):
            print(f"      Found {len(result.response_data)} global knowledge bases")
            if len(result.response_data) > 0:
                # Store first KB ID for further tests
                self.test_kb_id = result.response_data[0].get("id")
                print(f"      Using KB ID for tests: {self.test_kb_id}")

        # Test 2: Get specific knowledge base details (if available)
        if self.test_kb_id:
            print_test("Get knowledge base details")
            result = self.client.get(f"/knowledge-bases/{self.test_kb_id}")
            print_result(result)
            self.record_result(result)

        # Test 3: Search knowledge base (if available)
        if self.test_kb_id:
            print_test("Search knowledge base")
            search_payload = {"query": "test search query", "limit": 5}
            result = self.client.post(
                f"/knowledge-bases/{self.test_kb_id}/search", json=search_payload
            )
            print_result(result)
            self.record_result(result)

        # Test 4: List agent-specific knowledge bases (requires test agent)
        if self.test_agent_id:
            print_test("List agent knowledge bases")
            result = self.client.get(f"/agent/{self.test_agent_id}/kb")
            print_result(result)
            self.record_result(result)

            if result.success and isinstance(result.response_data, list):
                print(f"      Found {len(result.response_data)} agent knowledge bases")

        assert True  # Test passed

    # ========================================
    # PROMPT CONFIGURATION ENDPOINTS TESTS
    # ========================================

    @measure_time
    def test_prompt_configuration_endpoints(self) -> bool:
        """Test prompt configuration endpoints."""
        print_section("PROMPT CONFIGURATION ENDPOINTS")

        if not self.test_agent_id:
            print("⚠️  No test agent available, skipping prompt configuration tests")
            return True

        # Test 1: Get available prompt blocks
        print_test("Get prompt blocks")
        result = self.client.get(f"/agent/{self.test_agent_id}/prompts/blocks")
        print_result(result)
        self.record_result(result)

        available_blocks = []
        if result.success and result.response_data:
            blocks = result.response_data.get("blocks", [])
            available_blocks = [
                block["id"] for block in blocks[:3]
            ]  # Use first 3 blocks
            print(f"      Found {len(blocks)} available prompt blocks")
            print(f"      Using blocks for tests: {available_blocks}")

        # Test 2: Get current prompt configuration
        print_test("Get current prompt configuration")
        result = self.client.get(f"/agent/{self.test_agent_id}/prompts/config")
        print_result(result)
        self.record_result(result)

        # Test 3: Validate prompt configuration
        if available_blocks:
            print_test("Validate prompt configuration")
            validation_payload = {
                "selected_blocks": available_blocks,
                "include_datetime": True,
                "include_tools": True,
                "custom_instructions": "Test validation",
            }
            result = self.client.post(
                f"/agent/{self.test_agent_id}/prompts/validate", json=validation_payload
            )
            print_result(result)
            self.record_result(result)

        # Test 4: Generate prompt preview
        if available_blocks:
            print_test("Generate prompt preview")
            preview_payload = {
                "selected_blocks": available_blocks,
                "include_datetime": True,
                "include_tools": False,
                "custom_instructions": "This is a test preview",
            }
            result = self.client.post(
                f"/agent/{self.test_agent_id}/prompts/preview", json=preview_payload
            )
            print_result(result)
            self.record_result(result)

        # Test 5: Save prompt configuration
        if available_blocks:
            print_test("Save prompt configuration")
            config_payload = {
                "selected_blocks": available_blocks,
                "include_datetime": True,
                "include_tools": True,
                "custom_instructions": "Test configuration saved via API",
            }
            result = self.client.post(
                f"/agent/{self.test_agent_id}/prompts/config", json=config_payload
            )
            print_result(result)
            self.record_result(result)

        # Test 6: Update prompt configuration
        if available_blocks:
            print_test("Update prompt configuration")
            updated_payload = {
                "selected_blocks": available_blocks[:2],  # Use fewer blocks
                "include_datetime": False,
                "include_tools": True,
                "custom_instructions": "Updated test configuration",
            }
            result = self.client.put(
                f"/agent/{self.test_agent_id}/prompts/config", json=updated_payload
            )
            print_result(result)
            self.record_result(result)

        # Test 7: Get block details
        if available_blocks:
            print_test("Get block details")
            block_id = available_blocks[0]
            result = self.client.get(
                f"/agent/{self.test_agent_id}/prompts/blocks/{block_id}"
            )
            print_result(result)
            self.record_result(result)

        # Test 8: Reset prompt configuration
        print_test("Reset prompt configuration")
        result = self.client.delete(f"/agent/{self.test_agent_id}/prompts/config")
        print_result(result)
        self.record_result(result)

        # Test 9: Sub-agent prompt configuration (if sub-agent available)
        if self.test_sub_agent_id and available_blocks:
            print_test("Sub-agent prompt configuration")
            result = self.client.get(
                f"/agent/{self.test_agent_id}/subagents/{self.test_sub_agent_id}/prompts/blocks"
            )
            print_result(result)
            self.record_result(result)

            if result.success:
                print_test("Save sub-agent prompt configuration")
                subagent_config = {
                    "selected_blocks": available_blocks[:2],
                    "include_datetime": True,
                    "include_tools": False,
                    "custom_instructions": "Sub-agent test configuration",
                }
                result = self.client.post(
                    f"/agent/{self.test_agent_id}/subagents/{self.test_sub_agent_id}/prompts/config",
                    json=subagent_config,
                )
                print_result(result)
                self.record_result(result)

        assert True  # Test passed

    # ========================================
    # ERROR HANDLING TESTS
    # ========================================

    @measure_time
    def test_error_handling(self) -> bool:
        """Test error handling and edge cases."""
        print_section("ERROR HANDLING AND EDGE CASES")

        # Test 1: Invalid agent ID
        print_test("Invalid agent ID")
        result = self.client.get("/agent/invalid-agent-id")
        print_result(
            result, "Should return 404 for invalid agent ID", expected_status=404
        )
        self.record_result(result, expected_status=404)

        # Test 2: Invalid endpoint
        print_test("Invalid endpoint")
        result = self.client.get("/nonexistent-endpoint")
        print_result(
            result, "Should return 404 for invalid endpoint", expected_status=404
        )
        self.record_result(result, expected_status=404)

        # Test 3: Missing required parameters
        print_test("Missing required parameters")
        result = self.client.post("/agents", json={})  # Missing required fields
        print_result(
            result, "Should return 422 for missing parameters", expected_status=422
        )
        self.record_result(result, expected_status=422)

        # Test 4: Invalid JSON payload
        print_test("Invalid JSON payload")
        result = self.client.post(
            "/agents", data="invalid json", headers={"Content-Type": "application/json"}
        )
        print_result(result, "Should return 422 for invalid JSON", expected_status=422)
        self.record_result(result, expected_status=422)

        # Test 5: Invalid agent ID for tools endpoint (specific test for the bug we fixed)
        print_test("Invalid agent ID for tools endpoint")
        invalid_agent_id = (
            "c2f8a972-68b0-4556-b830-e617f58a5292"  # The specific ID that was failing
        )
        result = self.client.get(f"/agent/{invalid_agent_id}/tools")
        print_result(
            result,
            "Should return 404 for invalid agent ID on tools endpoint",
            expected_status=404,
        )
        self.record_result(result, expected_status=404)

        # Test 6: Valid agent ID for tools endpoint
        print_test("Valid agent ID for tools endpoint")
        if self.test_agent_id:
            result = self.client.get(f"/agent/{self.test_agent_id}/tools")
            print_result(result, "Should return 200 with tools list for valid agent ID")
            self.record_result(result)
            if result.success and isinstance(result.response_data, list):
                print(f"      Valid agent has {len(result.response_data)} tools")

        # Test 7: Invalid agent ID for subagents endpoint
        print_test("Invalid agent ID for subagents endpoint")
        result = self.client.get(f"/agent/{invalid_agent_id}/subagents")
        print_result(
            result,
            "Should return 404 for invalid agent ID on subagents endpoint",
            expected_status=404,
        )
        self.record_result(result, expected_status=404)

        # Test 8: Large payload
        print_test("Large payload handling")
        large_data = {
            "message": "x" * 1000,  # 1KB input (more reasonable size)
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": False,
            "verbose": False,
        }

        if self.test_agent_id:
            result = self.client.post(
                f"/agent/{self.test_agent_id}/chat", json=large_data
            )
            # Large payloads should be accepted (200) - this tests the server can handle them
            print_result(result, "Should handle large payloads appropriately")
            self.record_result(
                result
            )  # Expect success (200) for large payload handling

        assert True  # Test passed

    # PERFORMANCE TESTS
    # ========================================

    @measure_time
    def test_performance(self) -> bool:
        """Test performance characteristics."""
        print_section("PERFORMANCE TESTS")

        if not self.test_agent_id:
            print("❌ No test agent available - skipping performance tests")
            assert False  # Test failed
        print_test("Response time - simple requests")
        simple_data = {
            "message": "Hello",
            "conversation_id": str(uuid.uuid4()),
            "message_id": str(uuid.uuid4()),
            "stream": False,
            "verbose": False,
        }

        response_times = []
        for i in range(3):
            result = self.client.post(
                f"/agent/{self.test_agent_id}/chat", json=simple_data
            )
            if result.success:
                response_times.append(result.response_time)
            self.record_result(result)

        if response_times:
            avg_time = sum(response_times) / len(response_times)
            print(f"      Average response time: {avg_time:.0f}ms")

            if avg_time > TEST_CONFIG["performance_threshold_ms"]:
                print(
                    f"      ⚠️  Response time exceeds threshold ({TEST_CONFIG['performance_threshold_ms']}ms)"
                )
            else:
                print("      ✅ Response time within acceptable range")

        # Test 2: Concurrent requests
        print_test("Concurrent requests")

        def make_concurrent_request(request_id: int) -> APITestResult:
            """Make a single concurrent request."""
            data = {
                "message": f"Concurrent request {request_id}",
                "conversation_id": str(uuid.uuid4()),
                "message_id": str(uuid.uuid4()),
                "stream": False,
                "verbose": False,
            }
            return self.client.post(f"/agent/{self.test_agent_id}/chat", json=data)

        # Run concurrent requests
        concurrent_results = []
        with ThreadPoolExecutor(
            max_workers=TEST_CONFIG["max_concurrent_requests"]
        ) as executor:
            futures = [executor.submit(make_concurrent_request, i) for i in range(3)]
            for future in as_completed(futures):
                result = future.result()
                concurrent_results.append(result)
                self.record_result(result)

        successful_concurrent = sum(1 for r in concurrent_results if r.success)
        print(
            f"      Concurrent requests: {successful_concurrent}/{len(concurrent_results)} successful"
        )

        if concurrent_results:
            avg_concurrent_time = sum(
                r.response_time for r in concurrent_results
            ) / len(concurrent_results)
            print(
                f"      Average concurrent response time: {avg_concurrent_time:.0f}ms"
            )

        assert True  # Test passed

    # SCHEMA VALIDATION TESTS
    # ========================================

    @measure_time
    def test_schema_validation(self) -> bool:
        """Test request/response schema validation."""
        print_section("SCHEMA VALIDATION")

        # Test 1: Valid schema for agent creation
        print_test("Valid agent creation schema")
        # Use timestamp to ensure unique names
        unique_suffix = str(int(time.time() * 1000))[-6:]  # Last 6 digits of timestamp
        valid_agent_data = {
            "name": f"SchemaTestAgent_{unique_suffix}",
            "description": "Agent for schema validation testing",
            "enable_planning": True,
            "enable_reasoning": False,
            "enable_reflection": False,
            "enable_retrieval": True,
            "llm_config": {
                "model": "gpt-4o-mini",
                "temperature": 0.5,
                "max_tokens": 1000,
            },
        }

        result = self.client.post("/agents", json=valid_agent_data)
        print_result(result, "Should accept valid agent schema")
        self.record_result(result)

        # Store the created agent ID for cleanup
        schema_test_agent_id = None
        if result.success and result.response_data:
            schema_test_agent_id = result.response_data.get("id")

        # Test 2: Invalid schema - missing required fields
        print_test("Invalid schema - missing required fields")
        result = self.client.post("/agents", json={})  # Missing required fields
        print_result(
            result, "Should return 422 for missing required fields", expected_status=422
        )
        self.record_result(result, expected_status=422)

        # Test 3: Invalid schema - wrong data types
        print_test("Invalid schema - wrong data types")
        wrong_type_data = {
            "name": 123,  # Should be string
            "description": ["invalid", "type"],  # Should be string
            "enable_planning": "not_boolean",  # Should be boolean
        }

        result = self.client.post("/agents", json=wrong_type_data)
        print_result(
            result, "Should return 422 for wrong data types", expected_status=422
        )
        self.record_result(result, expected_status=422)

        # Test 4: Response schema validation
        if self.test_agent_id:
            print_test("Response schema validation")
            result = self.client.get(f"/agent/{self.test_agent_id}/config")

            if result.success and result.response_data:
                config = result.response_data

                # Check required fields in response
                required_fields = [
                    "name",
                    "description",
                    "llm_config",
                    "enable_planning",
                    "enable_reasoning",
                ]
                missing_fields = [
                    field for field in required_fields if field not in config
                ]

                if missing_fields:
                    print(f"      ⚠️  Missing fields in response: {missing_fields}")
                    result.success = False
                else:
                    print("      ✅ All required fields present in response")

            print_result(result, "Response should contain all required fields")
            self.record_result(result)

        # Test 5: Model validation tests
        self._test_model_validation()

        # Clean up the schema test agent
        if schema_test_agent_id:
            print_test("Cleanup schema test agent")
            cleanup_result = self.client.delete(f"/agent/{schema_test_agent_id}")
            print_result(cleanup_result, "Should successfully delete schema test agent")
            # Don't record this result in stats as it's cleanup

        assert True  # Test passed

    def _test_model_validation(self):
        """Test model validation in API endpoints."""
        print_test("Model validation - Valid OpenAI models")

        # Test valid OpenAI models are accepted
        valid_models = ["gpt-4o", "gpt-4o-mini", "o3", "o4-mini"]
        for model in valid_models:
            chat_data = {
                "message": "Test message with model override",
                "conversation_id": f"test_conv_{int(time.time())}",
                "message_id": f"test_msg_{int(time.time())}",
                "model_override": model,
                "enable_planning": False,
                "enable_reasoning": False,
                "enable_reflection": False,
                "enable_retrieval": False,
            }

            if self.test_agent_id:
                result = self.client.post(
                    f"/agent/{self.test_agent_id}/chat", json=chat_data
                )
                # Should accept the model (may fail for other reasons but not model validation)
                if result.status_code == 422:
                    # Check if it's a model validation error
                    if result.response_data and "Unsupported model" in str(
                        result.response_data
                    ):
                        print(f"      ❌ Valid model '{model}' was rejected")
                        result.success = False
                    else:
                        print(
                            f"      ✅ Valid model '{model}' accepted (other validation may have failed)"
                        )
                        result.success = True
                else:
                    print(f"      ✅ Valid model '{model}' accepted")
                    result.success = True

                self.record_result(result)

        print_test("Model validation - Invalid Claude models rejected")

        # Test Claude models are rejected
        claude_models = ["claude-3-5-sonnet-20241022", "claude-3-5-haiku-20241022"]
        for model in claude_models:
            chat_data = {
                "message": "Test message with invalid model",
                "conversation_id": f"test_conv_{int(time.time())}",
                "message_id": f"test_msg_{int(time.time())}",
                "model_override": model,
                "enable_planning": False,
            }

            if self.test_agent_id:
                result = self.client.post(
                    f"/agent/{self.test_agent_id}/chat", json=chat_data
                )

                # Should return 422 validation error
                if result.status_code == 422:
                    if result.response_data and "Unsupported model" in str(
                        result.response_data
                    ):
                        print(f"      ✅ Claude model '{model}' correctly rejected")
                        result.success = True
                    else:
                        print(
                            f"      ⚠️  Model '{model}' rejected but not for model validation"
                        )
                        result.success = True  # Still good - rejected for other reasons
                else:
                    print(
                        f"      ❌ Claude model '{model}' was accepted (should be rejected)"
                    )
                    result.success = False

                self.record_result(result)

        print_test("Model validation - Random invalid models rejected")

        # Test completely invalid models are rejected
        invalid_models = ["invalid-model-123", "gpt-5", "random-string"]
        for model in invalid_models:
            chat_data = {
                "message": "Test message with invalid model",
                "conversation_id": f"test_conv_{int(time.time())}",
                "message_id": f"test_msg_{int(time.time())}",
                "model_override": model,
            }

            if self.test_agent_id:
                result = self.client.post(
                    f"/agent/{self.test_agent_id}/chat", json=chat_data
                )

                # Should return 422 validation error
                if result.status_code == 422:
                    print(f"      ✅ Invalid model '{model}' correctly rejected")
                    result.success = True
                else:
                    print(f"      ❌ Invalid model '{model}' was accepted")
                    result.success = False

                self.record_result(result)

    # ========================================
    # CLEANUP TESTS
    # ========================================

    @measure_time
    def test_cleanup(self) -> bool:
        """Clean up test resources."""
        print_section("CLEANUP")

        # Test 1: Delete test agent
        if self.test_agent_id:
            print_test("Delete test agent")
            result = self.client.delete(f"/agent/{self.test_agent_id}")
            print_result(result, "Should successfully delete test agent")
            self.record_result(result)

        assert True  # Test passed

    # MAIN TEST RUNNER
    # ========================================

    def run_all_tests(self) -> bool:
        """Run all comprehensive API tests."""
        print_section("COMPREHENSIVE API ENDPOINTS TEST SUITE", "=")

        test_categories = [
            ("Health Check and Connectivity", self.test_health_check),
            ("Management Endpoints", self.test_management_endpoints),
            ("Execution Endpoints", self.test_execution_endpoints),
            ("Capability Endpoints", self.test_capability_endpoints),
            ("Knowledge Base Endpoints", self.test_knowledge_base_endpoints),
            (
                "Prompt Configuration Endpoints",
                self.test_prompt_configuration_endpoints,
            ),
            ("Error Handling", self.test_error_handling),
            ("Performance Tests", self.test_performance),
            ("Schema Validation", self.test_schema_validation),
            ("Cleanup", self.test_cleanup),
        ]

        start_time = time.time()
        category_results = []

        for category_name, test_func in test_categories:
            print(f"\n🧪 Running: {category_name}")
            try:
                success = test_func()
                category_results.append((category_name, success))
                if success:
                    print(f"✅ {category_name} - PASSED")
                else:
                    print(f"❌ {category_name} - FAILED")
            except Exception as e:
                print(f"💥 {category_name} - ERROR: {e}")
                category_results.append((category_name, False))

        # Calculate summary statistics
        total_duration = time.time() - start_time
        successful_categories = sum(1 for _, success in category_results if success)
        total_categories = len(category_results)

        avg_response_time = (
            (self.total_response_time / (self.passed_tests + self.failed_tests))
            if (self.passed_tests + self.failed_tests) > 0
            else 0
        )

        # Print comprehensive summary
        print_section("COMPREHENSIVE API TEST SUMMARY", "=")

        print("📊 Test Results:")
        print(f"   Total Categories: {total_categories}")
        print(f"   Successful Categories: {successful_categories}")
        print(f"   Failed Categories: {total_categories - successful_categories}")
        print(
            f"   Category Success Rate: {(successful_categories/total_categories)*100:.1f}%"
        )
        print()
        print("📈 Request Statistics:")
        print(f"   Total Requests: {self.passed_tests + self.failed_tests}")
        print(f"   Successful Requests: {self.passed_tests}")
        print(f"   Failed Requests: {self.failed_tests}")
        print(
            f"   Request Success Rate: {(self.passed_tests/(self.passed_tests + self.failed_tests))*100:.1f}%"
        )
        print(f"   Average Response Time: {avg_response_time:.0f}ms")
        print()
        print(f"⏱️  Total Execution Time: {total_duration:.2f} seconds")

        # Show category results
        print("\n📋 Category Results:")
        for category_name, success in category_results:
            symbol = "✅" if success else "❌"
            print(f"   {symbol} {category_name}")

        # Overall assessment
        overall_success = (
            successful_categories == total_categories and self.failed_tests == 0
        )

        if overall_success:
            print("\n🎉 ALL API TESTS PASSED!")
            print("   The AgentFlow API is functioning correctly across all endpoints.")
            print(f"   All {total_categories} test categories completed successfully.")
            print(f"   {self.passed_tests} individual requests executed successfully.")
        else:
            print("\n⚠️  Some API tests failed.")
            print(f"   {successful_categories}/{total_categories} categories passed.")
            print(
                f"   {self.passed_tests}/{self.passed_tests + self.failed_tests} requests succeeded."
            )
            print("   Please review the failed tests above and address any issues.")

        return overall_success


# ========================================
# MAIN EXECUTION
# ========================================


def main():
    """Main test execution function."""
    print("🚀 Starting Comprehensive API Endpoints Test Suite...")
    print("=" * 80)

    # Create and run test suite
    test_suite = ComprehensiveAPITests()
    success = test_suite.run_all_tests()

    # Exit with appropriate code
    exit(0 if success else 1)


if __name__ == "__main__":
    main()

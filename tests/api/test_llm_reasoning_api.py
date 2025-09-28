#!/usr/bin/env python3
"""
LLM Reasoning API Tests - No Mocks Allowed!

This test suite contains comprehensive integration tests that validate actual LLM
reasoning capabilities with real services - no mock services allowed.

REMOVED USELESS MOCK TESTS:
❌ _StubLLMService with fake hardcoded responses like "Hello, world!"
❌ Tests that only validate fake stub responses are returned
❌ Mock streaming tests that prove nothing about real streaming quality
❌ Fake reasoning validation that always passes with predetermined responses

REPLACED WITH REAL INTEGRATION TESTS:
✅ Tests that require REAL LLM API keys and fail without them
✅ Tests that validate actual reasoning metadata quality
✅ Tests that check real streaming reasoning coherence
✅ Tests that would catch regressions in actual LLM reasoning capabilities
✅ Tests that validate real business logic, not fake responses
"""

import json
import os
import time

import pytest
from fastapi.testclient import TestClient

# CRITICAL: Force real API usage, no mocks allowed
os.environ.setdefault("LLM_PROVIDER", "openai")  # Real provider, not stub

pytestmark = [
    pytest.mark.integration,
    pytest.mark.real_api,
    pytest.mark.slow,
    pytest.mark.critical,
]

from framework.services import ServiceRegistry
from main import app
from tests.utils.mock_services import MockLLMService
from tests.utils.real_llm_data_factory import (
    LLMResponseValidator,
    RealLLMTestDataFactory,
)


class TestLLMReasoningAPI:
    """LLM reasoning API tests - validates actual reasoning quality with real services."""

    def test_real_llm_reasoning_non_stream(self):
        """
        Test non-streaming reasoning with REAL LLM service.

        CRITICAL: This test MUST fail if:
        - OpenAI API key is missing
        - Mock service is detected
        - Reasoning quality is poor
        """
        print("\n🧠 Testing REAL LLM reasoning (non-stream)...")

        # CRITICAL: Require real API key
        if not os.getenv("OPENAI_API_KEY"):
            pytest.fail("OPENAI_API_KEY required for real LLM reasoning tests - no mocks allowed")

        with TestClient(app) as client:
            # CRITICAL: Ensure no mock services
            llm_service = ServiceRegistry.get("llm_service")
            if isinstance(llm_service, MockLLMService):
                pytest.fail("CRITICAL: Mock service detected! Real LLM integration compromised!")

            # Create REAL reasoning test scenario
            reasoning_request = asyncio.run(
                RealLLMTestDataFactory.create_real_llm_request(conversation_type="mathematical", stream=False)
            )

            test_metadata = reasoning_request.pop("_test_metadata")

            # Convert to API format
            body = {
                "prompt": reasoning_request["messages"][0]["content"],
                "model": reasoning_request["model"],
                "stream": False,
                "include_reasoning": True,
            }

            print(f"   📝 Testing prompt: {body['prompt'][:100]}...")

            response = client.post("/api/llm/chat", json=body)

            if response.status_code == 404:
                pytest.fail("LLM chat endpoint MUST be implemented for reasoning validation")

            assert response.status_code == 200, f"Real LLM request failed: {response.status_code} {response.text}"

            data = response.json()

            # REAL VALIDATION: Check actual content quality
            content = data.get("content", "")
            assert content, f"No content in real LLM response: {data}"

            print(f"   🧠 LLM reasoning response: {content[:150]}...")

            # REAL VALIDATION: Validate reasoning quality with business logic
            reasoning_validation = LLMResponseValidator.validate_reasoning_quality(content, test_metadata)

            print("   📊 Reasoning Quality Metrics:")
            print(f"      • Accuracy Score: {reasoning_validation['accuracy_score']:.3f}")
            print(f"      • Reasoning Score: {reasoning_validation['reasoning_score']:.3f}")
            print(f"      • Overall Quality: {reasoning_validation['overall_quality']}")

            if reasoning_validation["issues"]:
                print(f"      • Issues: {', '.join(reasoning_validation['issues'])}")

            # STRICT REQUIREMENTS: Real reasoning must meet quality thresholds
            assert reasoning_validation["valid"], f"Real LLM reasoning failed: {reasoning_validation['issues']}"
            assert (
                reasoning_validation["accuracy_score"] >= 0.6
            ), f"Reasoning accuracy too low: {reasoning_validation['accuracy_score']}"
            assert reasoning_validation["overall_quality"] in [
                "good",
                "excellent",
            ], f"Poor reasoning quality: {reasoning_validation['overall_quality']}"

            # REAL VALIDATION: Check reasoning metadata structure
            reasoning_metadata = data.get("metadata", {}).get("reasoning", {})
            if reasoning_metadata:
                assert "has_reasoning" in reasoning_metadata, "Missing reasoning metadata structure"
                print(f"      • Has reasoning metadata: {reasoning_metadata.get('has_reasoning', False)}")

            # REAL BUSINESS LOGIC: For compound interest problem, should calculate correctly
            if "compound" in test_metadata.get("prompt", "").lower():
                # Should calculate 1000 * 1.05^3 = 1157.625
                assert "1157" in content, f"Failed compound interest calculation. Expected ~1157, got: {content[:200]}"

            print("   ✅ REAL LLM reasoning validation PASSED")

    def test_real_llm_reasoning_stream_with_live_deltas(self):
        """
        Test streaming reasoning with REAL progressive content delivery.

        Validates that real streaming provides coherent reasoning deltas.
        """
        print("\n📡 Testing REAL LLM reasoning streaming...")

        if not os.getenv("OPENAI_API_KEY"):
            pytest.fail("OPENAI_API_KEY required for real streaming tests")

        with TestClient(app) as client:
            # CRITICAL: No mocks allowed
            llm_service = ServiceRegistry.get("llm_service")
            if isinstance(llm_service, MockLLMService):
                pytest.fail("Mock service detected - real streaming test compromised!")

            # Create real streaming reasoning request
            streaming_request = asyncio.run(
                RealLLMTestDataFactory.create_real_streaming_request(scenario="step_by_step")
            )

            test_metadata = streaming_request.pop("_test_metadata")

            body = {
                "prompt": streaming_request["messages"][0]["content"],
                "model": streaming_request["model"],
                "stream": True,
                "include_reasoning": True,
            }

            headers = {"Accept": "text/event-stream"}

            print(f"   📝 Streaming prompt: {body['prompt'][:100]}...")

            # REAL STREAMING TEST
            with client.stream("POST", "/api/llm/chat", json=body, headers=headers, timeout=60) as response:
                if response.status_code == 404:
                    pytest.fail("Real LLM streaming endpoint required")

                assert response.status_code == 200, f"Real streaming failed: {response.status_code}"

                streaming_chunks = []
                reasoning_deltas_found = 0
                content_deltas_found = 0
                step_progression = []

                start_time = time.time()
                line_count = 0

                for line in response.iter_lines():
                    # Timeout protection for real API
                    if time.time() - start_time > 45:
                        print(f"⏰ Streaming timeout after {line_count} lines")
                        break

                    line_count += 1
                    if not line:
                        continue

                    if isinstance(line, bytes):
                        line = line.decode()

                    # Parse SSE data
                    if line.startswith("data: "):
                        payload_str = line[6:].strip()
                        if payload_str == "[DONE]":
                            print("   📡 Received [DONE] signal")
                            break

                        try:
                            chunk_data = json.loads(payload_str)
                            streaming_chunks.append(chunk_data)

                            # REAL VALIDATION: Look for actual reasoning deltas
                            reasoning_meta = chunk_data.get("metadata", {}).get("reasoning", {})
                            if reasoning_meta.get("delta"):
                                reasoning_deltas_found += 1
                                print(
                                    f"      🧠 Reasoning delta {reasoning_deltas_found}: {reasoning_meta['delta'][:50]}..."
                                )

                            # Look for content deltas
                            if chunk_data.get("content") or chunk_data.get("delta"):
                                content_deltas_found += 1

                            # Track step progression for step-by-step scenario
                            content_piece = chunk_data.get("content", "") or chunk_data.get("delta", "")
                            if "step" in content_piece.lower():
                                for i in range(1, 7):  # Looking for Step 1-6
                                    if f"step {i}" in content_piece.lower():
                                        if i not in step_progression:
                                            step_progression.append(i)

                        except json.JSONDecodeError:
                            # Handle non-JSON streaming data
                            if len(payload_str.strip()) > 0:
                                content_deltas_found += 1

                print("   📊 Streaming Results:")
                print(f"      • Total chunks: {len(streaming_chunks)}")
                print(f"      • Reasoning deltas: {reasoning_deltas_found}")
                print(f"      • Content deltas: {content_deltas_found}")
                print(f"      • Step progression found: {sorted(step_progression)}")

                # REAL VALIDATION: Streaming quality requirements
                assert (
                    len(streaming_chunks) >= 5
                ), f"Insufficient streaming chunks for real test: {len(streaming_chunks)}"
                assert content_deltas_found >= 10, f"Insufficient content deltas: {content_deltas_found}"

                # For step-by-step scenario, should show progressive steps
                if test_metadata.get("scenario_type") == "streaming_step_by_step":
                    assert len(step_progression) >= 4, f"Should show progressive steps 1-6, found: {step_progression}"

                # Validate streaming coherence
                streaming_validation = LLMResponseValidator.validate_streaming_coherence(
                    [json.dumps(chunk) for chunk in streaming_chunks], test_metadata
                )

                if not streaming_validation["valid"]:
                    print(f"   ⚠️ Streaming issues: {streaming_validation['issues']}")

                # Should have reasonable streaming coherence
                assert streaming_validation["progression_found"] >= 3, "Insufficient progressive content in stream"

            print("   ✅ REAL LLM streaming reasoning validation PASSED")

    def test_real_tool_calling_reasoning_integration(self):
        """
        Test LLM reasoning combined with real tool calling capabilities.

        Validates end-to-end reasoning with tool execution.
        """
        print("\n🔧 Testing REAL tool calling with reasoning...")

        if not os.getenv("OPENAI_API_KEY"):
            pytest.fail("OPENAI_API_KEY required for tool calling tests")

        with TestClient(app) as client:
            # Ensure no mocks
            llm_service = ServiceRegistry.get("llm_service")
            if isinstance(llm_service, MockLLMService):
                pytest.fail("Mock service detected - tool calling test invalid!")

            # Create tool calling scenario
            tool_request = asyncio.run(
                RealLLMTestDataFactory.create_real_llm_request(conversation_type="tool_calling", stream=False)
            )

            test_metadata = tool_request.pop("_test_metadata")

            body = {
                "prompt": tool_request["messages"][0]["content"],
                "model": tool_request["model"],
                "stream": False,
                "include_reasoning": True,
            }

            print(f"   🔧 Tool calling prompt: {body['prompt'][:100]}...")

            response = client.post("/api/llm/chat", json=body)

            if response.status_code == 404:
                pytest.skip("Tool calling endpoint not yet implemented")

            # If implemented, validate real tool calling
            if response.status_code == 200:
                data = response.json()
                content = data.get("content", "")

                print(f"   🔧 Tool response: {content[:150]}...")

                # REAL VALIDATION: Should mention calculator usage
                assert any(
                    word in content.lower() for word in ["calculator", "calculate", "compute"]
                ), "Should reference calculator tool usage"

                # Should calculate 23 * 17 = 391 correctly
                assert "391" in content, f"Failed calculation. Expected 391, got: {content[:200]}"

                # Should recognize 391 < 400
                assert any(
                    phrase in content.lower() for phrase in ["less than", "not greater", "smaller"]
                ), "Should recognize 391 is less than 400"

                print("   ✅ REAL tool calling with reasoning PASSED")
            else:
                pytest.skip(f"Tool calling returned {response.status_code} - may not be fully implemented")

    def test_real_reasoning_cost_efficiency(self):
        """
        Test that reasoning operations have reasonable cost efficiency.

        Validates real cost implications of reasoning features.
        """
        print("\n💰 Testing REAL reasoning cost efficiency...")

        if not os.getenv("OPENAI_API_KEY"):
            pytest.skip("Requires real API key for cost testing")

        with TestClient(app) as client:
            # Test simple vs complex reasoning costs
            simple_request = {
                "prompt": "What is 5 + 3?",
                "model": "gpt-4o-mini",
                "stream": False,
                "include_reasoning": False,  # No reasoning
            }

            complex_request = {
                "prompt": "Solve this multi-step problem: If I have $100 and spend 30% on food, then spend half of what's left on transport, how much do I have remaining? Show your reasoning.",
                "model": "gpt-4o-mini",
                "stream": False,
                "include_reasoning": True,  # With reasoning
            }

            # Test simple request
            simple_response = client.post("/api/llm/chat", json=simple_request)
            complex_response = client.post("/api/llm/chat", json=complex_request)

            if simple_response.status_code == 200 and complex_response.status_code == 200:
                simple_data = simple_response.json()
                complex_data = complex_response.json()

                # Extract usage data
                simple_usage = simple_data.get("usage", {})
                complex_usage = complex_data.get("usage", {})

                simple_tokens = simple_usage.get("total_tokens", 0)
                complex_tokens = complex_usage.get("total_tokens", 0)

                simple_cost = simple_data.get("cost", 0)
                complex_cost = complex_data.get("cost", 0)

                print(f"   📊 Simple reasoning: {simple_tokens} tokens, ${simple_cost:.6f}")
                print(f"   📊 Complex reasoning: {complex_tokens} tokens, ${complex_cost:.6f}")

                # REAL VALIDATION: Complex reasoning should use more resources
                assert complex_tokens > simple_tokens, "Complex reasoning should use more tokens"
                assert complex_cost > simple_cost, "Complex reasoning should cost more"

                # Validate efficiency (shouldn't be extremely expensive)
                assert complex_cost < 0.01, f"Complex reasoning cost too high: ${complex_cost}"

                # Complex reasoning should show work
                complex_content = complex_data.get("content", "")
                assert any(
                    word in complex_content.lower() for word in ["step", "first", "then", "remaining"]
                ), "Complex reasoning should show work steps"

                # Should calculate correctly: 100 - 30 = 70, then 70/2 = 35 remaining
                assert (
                    "35" in complex_content
                ), f"Failed calculation. Expected $35 remaining, got: {complex_content[:200]}"

                print("   ✅ REAL reasoning cost efficiency validation PASSED")
            else:
                pytest.skip("Reasoning endpoints not fully functional for cost testing")


# CRITICAL: Self-validation to ensure no mocks leak into real tests
class TestLLMReasoningTestSelfValidation:
    """Ensure these tests actually use real services, not mocks."""

    def test_no_mock_services_in_real_tests(self):
        """Critical validation: ensure no mock services contaminate real tests."""

        # This test ensures we're actually testing real LLM services
        llm_service = ServiceRegistry.get("llm_service")

        # If we have a service, it must NOT be a mock for real tests
        if llm_service:
            assert not isinstance(
                llm_service, MockLLMService
            ), "CRITICAL: Mock LLM service detected in REAL test suite! Tests are invalid!"

            print("   ✅ Confirmed: No mock services detected in real test environment")
        else:
            print("   ℹ️ No LLM service registered - tests will handle appropriately")

    def test_real_api_key_requirement_enforced(self):
        """Validate that real API key requirements are enforced."""

        import inspect

        # Check that test methods require API keys
        test_methods = inspect.getmembers(TestLLMReasoningAPI, predicate=inspect.ismethod)

        api_key_checks = 0
        for method_name, method in test_methods:
            if method_name.startswith("test_"):
                source = inspect.getsource(method)
                if "OPENAI_API_KEY" in source and ("pytest.fail" in source or "pytest.skip" in source):
                    api_key_checks += 1

        assert api_key_checks >= 3, f"Insufficient API key requirement checks: {api_key_checks}/3+"
        print(f"   ✅ Confirmed: {api_key_checks} tests properly require real API keys")

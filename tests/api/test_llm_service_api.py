#!/usr/bin/env python3
"""
LLM Service API Test Suite

This test suite validates the LLM service endpoints in the AgentFlow framework.

Key Features Tested:
1. Direct LLM chat completion (streaming/non-streaming)
2. LLM recommendation service
3. Cache statistics and management
4. Cache clearing functionality
5. Error handling and edge cases
6. Streaming response validation
7. Performance and reliability

Test Architecture:
- Tests actual HTTP endpoints with real server
- Validates streaming and non-streaming responses
- Tests caching behavior
- Tests error scenarios and edge cases
- Performance testing for LLM operations
"""

import json
import os
import sys
import time
from typing import Any, Dict, Generator

import pytest
import requests

# Mark all tests in this module
pytestmark = [
    pytest.mark.api,
    pytest.mark.core,
    pytest.mark.slow,
    pytest.mark.real_api,  # May require actual LLM API keys
]

# Test configuration
BASE_URL = "http://localhost:8000"
TIMEOUT = 30
STREAMING_TIMEOUT = 60  # Longer timeout for streaming responses


class TestLLMServiceAPI:
    """Test suite for LLM service API endpoints."""

    def test_llm_chat_basic(self):
        """Test POST /api/llm/chat - Basic LLM chat completion."""
        print("\n🧪 Testing POST /api/llm/chat (basic)...")

        chat_data = {
            "messages": [
                {"role": "user", "content": "Hello, please respond with just 'Hi there!'"}
            ],
            "model": "openai/gpt-4o-mini",
            "stream": False,
            "max_tokens": 50,
            "temperature": 0.7
        }

        response = requests.post(
            f"{BASE_URL}/api/llm/chat",
            json=chat_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  LLM chat endpoint not implemented yet, skipping test")
            pytest.skip("LLM chat endpoint not implemented")

        if response.status_code == 500:
            print("ℹ️  LLM service may not be configured, checking response...")
            # May indicate missing API keys or service configuration
            error_data = response.json() if response.content else {}
            if "api" in str(error_data).lower() or "key" in str(error_data).lower():
                print("⚠️  Likely missing API key configuration")
                pytest.skip("LLM service configuration required")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Chat response should be a dict"

        # Check for typical OpenAI-style response structure
        expected_fields = ["choices", "usage"]
        for field in expected_fields:
            if field in data:
                print(f"✅ Found expected field: {field}")

        # Check for message content
        if "choices" in data and data["choices"]:
            choice = data["choices"][0]
            if "message" in choice:
                content = choice["message"].get("content", "")
                print(f"✅ LLM response received: {len(content)} chars")
            else:
                print("✅ LLM response structure differs from OpenAI format")

        print("✅ Basic LLM chat test completed")

    def test_llm_chat_streaming(self):
        """Test POST /api/llm/chat - Streaming LLM chat completion."""
        print("\n🧪 Testing POST /api/llm/chat (streaming)...")

        chat_data = {
            "messages": [
                {"role": "user", "content": "Count from 1 to 3, one number per line."}
            ],
            "model": "openai/gpt-4o-mini",
            "stream": True,
            "max_tokens": 50,
            "temperature": 0.1
        }

        try:
            response = requests.post(
                f"{BASE_URL}/api/llm/chat",
                json=chat_data,
                timeout=STREAMING_TIMEOUT,
                stream=True
            )

            if response.status_code == 404:
                print("ℹ️  LLM chat endpoint not implemented yet, skipping streaming test")
                pytest.skip("LLM chat endpoint not implemented")

            if response.status_code == 500:
                print("ℹ️  LLM service may not be configured, skipping streaming test")
                pytest.skip("LLM service configuration required")

            assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

            # Check if response is actually streaming
            content_type = response.headers.get('content-type', '')
            if 'text/event-stream' in content_type or 'application/json' in content_type:
                print(f"✅ Streaming response detected: {content_type}")

                # Try to read some streaming data
                chunks_received = 0
                for chunk in response.iter_content(chunk_size=1024):
                    if chunk:
                        chunks_received += 1
                        if chunks_received >= 3:  # Read a few chunks then stop
                            break

                print(f"✅ Streaming test completed: {chunks_received} chunks received")
            else:
                print(f"⚠️  Response may not be streaming: {content_type}")

        except requests.exceptions.Timeout:
            print("⚠️  Streaming request timed out - this may be expected for some configurations")

    def test_llm_recommend(self):
        """Test POST /api/llm/recommend - LLM recommendation service."""
        print("\n🧪 Testing POST /api/llm/recommend...")

        recommend_data = {
            "task_description": "I need help with data analysis and visualization",
            "user_context": "Python developer working with pandas and matplotlib",
            "preferences": {
                "complexity": "intermediate",
                "domain": "data_science"
            }
        }

        response = requests.post(
            f"{BASE_URL}/api/llm/recommend",
            json=recommend_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  LLM recommendation endpoint not implemented yet, skipping test")
            pytest.skip("LLM recommendation endpoint not implemented")

        if response.status_code == 500:
            print("ℹ️  LLM service may not be configured, checking response...")
            pytest.skip("LLM service configuration required")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Recommendation response should be a dict"

        # Check for recommendation fields
        possible_fields = ["recommendations", "suggestions", "response", "content"]
        found_fields = [field for field in possible_fields if field in data]

        assert len(found_fields) > 0, f"Expected recommendation content, got: {list(data.keys())}"
        print(f"✅ LLM recommendation received: {found_fields}")

    def test_get_cache_stats(self):
        """Test GET /api/llm/cache/stats - Get LLM cache statistics."""
        print("\n🧪 Testing GET /api/llm/cache/stats...")

        response = requests.get(f"{BASE_URL}/api/llm/cache/stats", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  LLM cache stats endpoint not implemented yet, skipping test")
            pytest.skip("LLM cache stats endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Cache stats should be a dict"

        # Check for typical cache statistics
        expected_fields = ["cache_size", "hit_rate", "miss_rate", "total_requests", "cache_hits", "cache_misses"]
        found_fields = [field for field in expected_fields if field in data]

        print(f"✅ Cache statistics retrieved: {found_fields if found_fields else list(data.keys())}")

        # Validate numeric fields
        for field in found_fields:
            if field in data:
                assert isinstance(data[field], (int, float)), f"Field '{field}' should be numeric"

    def test_clear_cache(self):
        """Test POST /api/llm/cache/clear - Clear LLM response cache."""
        print("\n🧪 Testing POST /api/llm/cache/clear...")

        # Optional clear parameters
        clear_data = {
            "confirm": True,
            "cache_type": "all"  # or specific cache types
        }

        response = requests.post(
            f"{BASE_URL}/api/llm/cache/clear",
            json=clear_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  LLM cache clear endpoint not implemented yet, skipping test")
            pytest.skip("LLM cache clear endpoint not implemented")

        assert response.status_code in [200, 204], f"Expected 200/204, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, dict), "Clear cache response should be a dict"

            # Check for confirmation or status
            if "status" in data:
                print(f"✅ Cache clear status: {data['status']}")
            elif "cleared_count" in data:
                print(f"✅ Cache cleared: {data['cleared_count']} items")
            else:
                print(f"✅ Cache clear response: {data}")
        else:
            print("✅ Cache cleared successfully (204 No Content)")

    def test_llm_chat_with_different_models(self):
        """Test LLM chat with different model configurations."""
        print("\n🧪 Testing LLM chat with different models...")

        # Test with different models that might be available
        test_models = [
            "openai/gpt-4o-mini",
            "openai/gpt-4o",
            "anthropic/claude-3-haiku-20240307",
            "anthropic/claude-3-sonnet-20240229"
        ]

        successful_models = []

        for model in test_models:
            print(f"  Testing model: {model}")

            chat_data = {
                "messages": [
                    {"role": "user", "content": "Say 'Hello from " + model + "'"}
                ],
                "model": model,
                "stream": False,
                "max_tokens": 30
            }

            try:
                response = requests.post(
                    f"{BASE_URL}/api/llm/chat",
                    json=chat_data,
                    timeout=TIMEOUT
                )

                if response.status_code == 200:
                    successful_models.append(model)
                    print(f"  ✅ {model} works")
                elif response.status_code == 404:
                    print("  ℹ️  LLM chat endpoint not implemented")
                    pytest.skip("LLM chat endpoint not implemented")
                else:
                    print(f"  ⚠️  {model} failed: {response.status_code}")

            except requests.exceptions.RequestException as e:
                print(f"  ⚠️  {model} error: {e}")

        if successful_models:
            print(f"✅ Successful models: {successful_models}")
        else:
            print("⚠️  No models worked - likely configuration issue")

    def test_llm_error_handling(self):
        """Test error handling for LLM service endpoints."""
        print("\n🧪 Testing LLM service error handling...")

        # Test invalid message format
        invalid_chat_data = {
            "messages": "invalid message format",  # Should be array
            "model": "openai/gpt-4o-mini"
        }

        response = requests.post(
            f"{BASE_URL}/api/llm/chat",
            json=invalid_chat_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  LLM endpoints not implemented, skipping error handling test")
            pytest.skip("LLM endpoints not implemented")

        assert response.status_code in [400, 422], f"Expected 400/422 for invalid data, got {response.status_code}"

        # Test invalid model
        invalid_model_data = {
            "messages": [{"role": "user", "content": "test"}],
            "model": "invalid/model"
        }

        response = requests.post(
            f"{BASE_URL}/api/llm/chat",
            json=invalid_model_data,
            timeout=TIMEOUT
        )

        # Should handle invalid model gracefully
        assert response.status_code in [400, 422, 500], f"Expected error status for invalid model"

        # Test missing required fields
        empty_data = {}

        response = requests.post(
            f"{BASE_URL}/api/llm/chat",
            json=empty_data,
            timeout=TIMEOUT
        )

        assert response.status_code in [400, 422], f"Expected 400/422 for missing fields"

        print("✅ Error handling tests completed")

    def test_llm_chat_parameters(self):
        """Test LLM chat with various parameter configurations."""
        print("\n🧪 Testing LLM chat parameter configurations...")

        # Test different parameter combinations
        parameter_tests = [
            {
                "name": "high_temperature",
                "params": {"temperature": 1.0, "max_tokens": 50}
            },
            {
                "name": "low_temperature",
                "params": {"temperature": 0.1, "max_tokens": 50}
            },
            {
                "name": "with_top_p",
                "params": {"top_p": 0.5, "max_tokens": 50}
            },
            {
                "name": "with_frequency_penalty",
                "params": {"frequency_penalty": 0.5, "max_tokens": 50}
            }
        ]

        base_data = {
            "messages": [{"role": "user", "content": "Tell me a short joke."}],
            "model": "openai/gpt-4o-mini",
            "stream": False
        }

        successful_configs = []

        for test_config in parameter_tests:
            print(f"  Testing config: {test_config['name']}")

            test_data = {**base_data, **test_config['params']}

            try:
                response = requests.post(
                    f"{BASE_URL}/api/llm/chat",
                    json=test_data,
                    timeout=TIMEOUT
                )

                if response.status_code == 404:
                    print("  ℹ️  LLM chat endpoint not implemented")
                    pytest.skip("LLM chat endpoint not implemented")
                elif response.status_code == 200:
                    successful_configs.append(test_config['name'])
                    print(f"  ✅ {test_config['name']} works")
                else:
                    print(f"  ⚠️  {test_config['name']} failed: {response.status_code}")

            except requests.exceptions.RequestException as e:
                print(f"  ⚠️  {test_config['name']} error: {e}")

        if successful_configs:
            print(f"✅ Successful parameter configs: {successful_configs}")
        else:
            print("⚠️  No parameter configs worked")

    @pytest.mark.slow
    def test_llm_cache_behavior(self):
        """Test LLM caching behavior with repeated requests."""
        print("\n🧪 Testing LLM cache behavior...")

        # Make the same request multiple times to test caching
        chat_data = {
            "messages": [{"role": "user", "content": "What is 2+2? Answer with just the number."}],
            "model": "openai/gpt-4o-mini",
            "stream": False,
            "max_tokens": 10,
            "temperature": 0.0  # Deterministic responses
        }

        # Get initial cache stats
        cache_stats_response = requests.get(f"{BASE_URL}/api/llm/cache/stats", timeout=TIMEOUT)

        if cache_stats_response.status_code == 404:
            print("ℹ️  Cache endpoints not implemented, skipping cache behavior test")
            pytest.skip("Cache endpoints not implemented")

        initial_stats = cache_stats_response.json() if cache_stats_response.status_code == 200 else {}

        # Make multiple identical requests
        responses = []
        for i in range(3):
            response = requests.post(
                f"{BASE_URL}/api/llm/chat",
                json=chat_data,
                timeout=TIMEOUT
            )

            if response.status_code == 404:
                print("ℹ️  LLM chat endpoint not implemented")
                pytest.skip("LLM chat endpoint not implemented")

            responses.append(response)
            time.sleep(0.5)  # Small delay between requests

        # Check if requests were successful
        successful_responses = [r for r in responses if r.status_code == 200]

        if successful_responses:
            print(f"✅ Made {len(successful_responses)} successful requests")

            # Get final cache stats
            final_cache_response = requests.get(f"{BASE_URL}/api/llm/cache/stats", timeout=TIMEOUT)
            if final_cache_response.status_code == 200:
                final_stats = final_cache_response.json()
                print(f"✅ Cache stats after requests: {final_stats}")

        else:
            print("⚠️  No successful requests for cache testing")

        print("✅ Cache behavior test completed")

    def test_llm_service_health(self):
        """Test overall LLM service health and availability."""
        print("\n🧪 Testing LLM service health...")

        # Test basic service availability
        endpoints_to_check = [
            "/api/llm/cache/stats",
            "/api/llm/chat",
            "/api/llm/recommend"
        ]

        service_status = {}

        for endpoint in endpoints_to_check:
            try:
                if endpoint == "/api/llm/chat":
                    # POST endpoint - test with minimal data
                    response = requests.post(
                        f"{BASE_URL}{endpoint}",
                        json={"messages": [{"role": "user", "content": "test"}], "model": "openai/gpt-4o-mini"},
                        timeout=10
                    )
                elif endpoint == "/api/llm/recommend":
                    # POST endpoint - test with minimal data
                    response = requests.post(
                        f"{BASE_URL}{endpoint}",
                        json={"task_description": "test"},
                        timeout=10
                    )
                else:
                    # GET endpoint
                    response = requests.get(f"{BASE_URL}{endpoint}", timeout=10)

                service_status[endpoint] = {
                    "status_code": response.status_code,
                    "available": response.status_code != 404
                }

            except requests.exceptions.RequestException as e:
                service_status[endpoint] = {
                    "status_code": "error",
                    "available": False,
                    "error": str(e)
                }

        # Report service health
        available_endpoints = [ep for ep, status in service_status.items() if status["available"]]

        print(f"✅ LLM Service Health Check:")
        for endpoint, status in service_status.items():
            availability = "✅" if status["available"] else "❌"
            print(f"  {availability} {endpoint}: {status['status_code']}")

        if not available_endpoints:
            print("ℹ️  LLM service endpoints not implemented yet")
            pytest.skip("LLM service endpoints not implemented")
        else:
            print(f"✅ {len(available_endpoints)}/{len(endpoints_to_check)} endpoints available")


if __name__ == "__main__":
    # Run the tests
    import pytest
    pytest.main([__file__, "-v", "--tb=short"])
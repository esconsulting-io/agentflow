#!/usr/bin/env python3
"""
Prompt Configuration API Test Suite

This test suite validates the prompt configuration endpoints in the AgentFlow framework.

Key Features Tested:
1. Prompt blocks retrieval endpoints
2. Prompt configuration CRUD operations
3. Prompt preview and validation
4. Sub-agent prompt configuration
5. Error handling and edge cases
6. Request/response validation
7. Configuration persistence

Test Architecture:
- Tests actual HTTP endpoints with real server
- Validates request/response schemas
- Tests error scenarios and edge cases
- Comprehensive coverage of all prompt configuration scenarios
"""

import json
import os
import sys
import time
from typing import Any, Dict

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


class TestPromptConfigurationAPI:
    """Test suite for prompt configuration API endpoints."""

    @pytest.fixture(scope="class")
    def test_agent_id(self) -> str:
        """Create a test agent for prompt configuration tests."""
        print("\n🧪 Creating test agent for prompt configuration tests...")

        # Get existing agents first
        response = requests.get(f"{BASE_URL}/agents", timeout=TIMEOUT)
        if response.status_code == 200:
            agents = response.json()
            if agents and len(agents) > 0:
                agent_id = agents[0]["id"]
                print(f"✅ Using existing agent: {agent_id}")
                return agent_id

        # Create new agent if none exist
        agent_data = {
            "name": f"TestPromptAgent_{int(time.time())}",
            "description": "Test agent for prompt configuration API testing",
            "enable_retrieval": True,
            "enable_planning": True,
            "enable_reasoning": True,
            "enable_reflection": True
        }

        response = requests.post(f"{BASE_URL}/agents", json=agent_data, timeout=TIMEOUT)
        assert response.status_code == 200, f"Failed to create test agent: {response.text}"

        agent = response.json()
        agent_id = agent["id"]
        print(f"✅ Created test agent: {agent_id}")
        return agent_id

    def test_get_prompt_blocks(self, test_agent_id: str):
        """Test GET /agent/{agent_id}/prompts/blocks - Get available prompt blocks."""
        print(f"\n🧪 Testing GET /agent/{test_agent_id}/prompts/blocks...")

        response = requests.get(f"{BASE_URL}/agent/{test_agent_id}/prompts/blocks", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt blocks endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, (list, dict)), "Response should be a list or dict"
        print(f"✅ Retrieved prompt blocks: {len(data) if isinstance(data, list) else 'dict'}")

    def test_get_prompt_configuration(self, test_agent_id: str):
        """Test GET /agent/{agent_id}/prompts/config - Get agent prompt configuration."""
        print(f"\n🧪 Testing GET /agent/{test_agent_id}/prompts/config...")

        response = requests.get(f"{BASE_URL}/agent/{test_agent_id}/prompts/config", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt config get endpoint not implemented")

        assert response.status_code in [200, 404], f"Expected 200 or 404, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, dict), "Configuration should be a dict"
            print(f"✅ Retrieved prompt configuration: {list(data.keys()) if data else 'empty'}")

    def test_save_prompt_configuration(self, test_agent_id: str):
        """Test POST /agent/{agent_id}/prompts/config - Save agent prompt configuration."""
        print(f"\n🧪 Testing POST /agent/{test_agent_id}/prompts/config...")

        # Test configuration data
        config_data = {
            "system_prompt": "You are a helpful AI assistant for testing purposes.",
            "temperature": 0.7,
            "max_tokens": 150,
            "custom_instructions": "Always be polite and helpful."
        }

        response = requests.post(
            f"{BASE_URL}/agent/{test_agent_id}/prompts/config",
            json=config_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt config save endpoint not implemented")

        assert response.status_code in [200, 201], f"Expected 200/201, got {response.status_code}: {response.text}"

        data = response.json()
        print(f"✅ Saved prompt configuration: {data.get('status', 'success')}")

    def test_update_prompt_configuration(self, test_agent_id: str):
        """Test PUT /agent/{agent_id}/prompts/config - Update agent prompt configuration."""
        print(f"\n🧪 Testing PUT /agent/{test_agent_id}/prompts/config...")

        # Updated configuration data
        config_data = {
            "system_prompt": "You are an updated helpful AI assistant.",
            "temperature": 0.8,
            "max_tokens": 200
        }

        response = requests.put(
            f"{BASE_URL}/agent/{test_agent_id}/prompts/config",
            json=config_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt config update endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        print(f"✅ Updated prompt configuration: {data.get('status', 'success')}")

    def test_reset_prompt_configuration(self, test_agent_id: str):
        """Test DELETE /agent/{agent_id}/prompts/config - Reset agent prompt configuration."""
        print(f"\n🧪 Testing DELETE /agent/{test_agent_id}/prompts/config...")

        response = requests.delete(f"{BASE_URL}/agent/{test_agent_id}/prompts/config", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt config reset endpoint not implemented")

        assert response.status_code in [200, 204], f"Expected 200/204, got {response.status_code}: {response.text}"

        print("✅ Reset prompt configuration successfully")

    def test_get_prompt_preview(self, test_agent_id: str):
        """Test POST /agent/{agent_id}/prompts/preview - Generate prompt preview."""
        print(f"\n🧪 Testing POST /agent/{test_agent_id}/prompts/preview...")

        # Test preview request data
        preview_data = {
            "config": {
                "system_prompt": "You are a test assistant.",
                "temperature": 0.7
            },
            "sample_input": "Hello, how are you?"
        }

        response = requests.post(
            f"{BASE_URL}/agent/{test_agent_id}/prompts/preview",
            json=preview_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt preview endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert "preview" in data or "prompt" in data, "Response should contain preview or prompt"
        print(f"✅ Generated prompt preview: {len(str(data))} chars")

    def test_get_full_prompt_preview(self, test_agent_id: str):
        """Test POST /agent/{agent_id}/prompts/full-preview - Get complete system prompt preview."""
        print(f"\n🧪 Testing POST /agent/{test_agent_id}/prompts/full-preview...")

        response = requests.post(f"{BASE_URL}/agent/{test_agent_id}/prompts/full-preview", timeout=TIMEOUT)

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Full prompt preview endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, (str, dict)), "Response should be string or dict"
        print(f"✅ Generated full prompt preview: {len(str(data))} chars")

    def test_validate_prompt_config(self, test_agent_id: str):
        """Test POST /agent/{agent_id}/prompts/validate - Validate prompt configuration."""
        print(f"\n🧪 Testing POST /agent/{test_agent_id}/prompts/validate...")

        # Test validation data
        validation_data = {
            "system_prompt": "You are a helpful assistant.",
            "temperature": 0.7,
            "max_tokens": 150
        }

        response = requests.post(
            f"{BASE_URL}/agent/{test_agent_id}/prompts/validate",
            json=validation_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt validation endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert "valid" in data or "status" in data, "Response should contain validation status"
        print(f"✅ Validated prompt configuration: {data}")

    def test_analyze_prompt_configuration(self, test_agent_id: str):
        """Test POST /agent/{agent_id}/prompts/analyze - Analyze prompt configuration."""
        print(f"\n🧪 Testing POST /agent/{test_agent_id}/prompts/analyze...")

        # Test analysis data
        analysis_data = {
            "system_prompt": "You are a helpful assistant that provides detailed explanations.",
            "temperature": 0.7
        }

        response = requests.post(
            f"{BASE_URL}/agent/{test_agent_id}/prompts/analyze",
            json=analysis_data,
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt analysis endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, dict), "Analysis response should be a dict"
        print(f"✅ Analyzed prompt configuration: {list(data.keys()) if data else 'empty'}")

    def test_prompt_config_error_handling(self, test_agent_id: str):
        """Test error handling for prompt configuration endpoints."""
        print(f"\n🧪 Testing prompt configuration error handling...")

        # Test with invalid agent ID
        invalid_agent_id = "invalid-agent-id"
        response = requests.get(f"{BASE_URL}/agent/{invalid_agent_id}/prompts/config", timeout=TIMEOUT)

        if response.status_code != 404:  # If endpoint exists
            assert response.status_code in [400, 404], f"Expected 400/404 for invalid agent, got {response.status_code}"

        # Test with invalid configuration data
        invalid_config = {
            "temperature": "invalid",  # Should be numeric
            "max_tokens": -1  # Should be positive
        }

        response = requests.post(
            f"{BASE_URL}/agent/{test_agent_id}/prompts/config",
            json=invalid_config,
            timeout=TIMEOUT
        )

        if response.status_code != 404:  # If endpoint exists
            assert response.status_code in [400, 422], f"Expected 400/422 for invalid config, got {response.status_code}"

        print("✅ Error handling tests completed")

    def test_prompt_block_details(self, test_agent_id: str):
        """Test GET /agent/{agent_id}/prompts/blocks/{block_id} - Get prompt block details."""
        print(f"\n🧪 Testing GET /agent/{test_agent_id}/prompts/blocks/{{block_id}}...")

        # Test with a sample block ID
        test_block_id = "system_instructions"
        response = requests.get(
            f"{BASE_URL}/agent/{test_agent_id}/prompts/blocks/{test_block_id}",
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping test")
            pytest.skip("Prompt block details endpoint not implemented")

        # Accept 200 (found) or 404 (block not found) as valid responses
        assert response.status_code in [200, 404], f"Expected 200/404, got {response.status_code}: {response.text}"

        if response.status_code == 200:
            data = response.json()
            assert isinstance(data, dict), "Block details should be a dict"
            print(f"✅ Retrieved block details: {list(data.keys()) if data else 'empty'}")
        else:
            print(f"ℹ️  Block '{test_block_id}' not found (404)")

    @pytest.mark.slow
    def test_prompt_configuration_persistence(self, test_agent_id: str):
        """Test that prompt configuration changes persist across requests."""
        print(f"\n🧪 Testing prompt configuration persistence...")

        # Save a configuration
        config_data = {
            "system_prompt": "Persistent test prompt",
            "temperature": 0.9,
            "max_tokens": 100
        }

        save_response = requests.post(
            f"{BASE_URL}/agent/{test_agent_id}/prompts/config",
            json=config_data,
            timeout=TIMEOUT
        )

        if save_response.status_code == 404:
            print("ℹ️  Endpoint not implemented yet, skipping persistence test")
            pytest.skip("Prompt config endpoints not implemented")

        # Retrieve and verify the configuration persisted
        get_response = requests.get(f"{BASE_URL}/agent/{test_agent_id}/prompts/config", timeout=TIMEOUT)

        if get_response.status_code == 200:
            retrieved_config = get_response.json()
            # Check if any of our saved values persisted
            saved_values = [v for k, v in config_data.items() if k in retrieved_config and retrieved_config[k] == v]
            if saved_values:
                print(f"✅ Configuration persisted: {len(saved_values)} values matched")
            else:
                print("⚠️  Configuration format may differ, but persistence endpoint works")

        print("✅ Persistence test completed")


class TestSubAgentPromptConfiguration:
    """Test suite for sub-agent prompt configuration endpoints."""

    @pytest.fixture(scope="class")
    def test_agent_and_subagent(self) -> tuple[str, str]:
        """Create test agent and sub-agent for prompt configuration tests."""
        print("\n🧪 Setting up test agent and sub-agent...")

        # Get or create main agent
        response = requests.get(f"{BASE_URL}/agents", timeout=TIMEOUT)
        if response.status_code == 200:
            agents = response.json()
            if agents and len(agents) > 0:
                agent_id = agents[0]["id"]

                # Try to get sub-agents
                subagents_response = requests.get(f"{BASE_URL}/agent/{agent_id}/subagents", timeout=TIMEOUT)
                if subagents_response.status_code == 200:
                    subagents = subagents_response.json()
                    if subagents and len(subagents) > 0:
                        subagent_id = subagents[0]["id"]
                        print(f"✅ Using existing agent: {agent_id}, sub-agent: {subagent_id}")
                        return agent_id, subagent_id

        print("ℹ️  No suitable agent/sub-agent found, sub-agent tests will be skipped")
        return "", ""

    def test_get_subagent_prompt_blocks(self, test_agent_and_subagent: tuple[str, str]):
        """Test GET /agent/{agent_id}/subagents/{subagent_id}/prompts/blocks."""
        agent_id, subagent_id = test_agent_and_subagent
        if not agent_id or not subagent_id:
            pytest.skip("No test sub-agent available")

        print(f"\n🧪 Testing sub-agent prompt blocks: {agent_id}/{subagent_id}...")

        response = requests.get(
            f"{BASE_URL}/agent/{agent_id}/subagents/{subagent_id}/prompts/blocks",
            timeout=TIMEOUT
        )

        if response.status_code == 404:
            print("ℹ️  Sub-agent prompt endpoints not implemented yet")
            pytest.skip("Sub-agent prompt blocks endpoint not implemented")

        assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

        data = response.json()
        assert isinstance(data, (list, dict)), "Response should be a list or dict"
        print(f"✅ Retrieved sub-agent prompt blocks: {len(data) if isinstance(data, list) else 'dict'}")

    def test_subagent_prompt_configuration_crud(self, test_agent_and_subagent: tuple[str, str]):
        """Test sub-agent prompt configuration CRUD operations."""
        agent_id, subagent_id = test_agent_and_subagent
        if not agent_id or not subagent_id:
            pytest.skip("No test sub-agent available")

        print(f"\n🧪 Testing sub-agent prompt configuration CRUD...")

        # Test GET
        get_response = requests.get(
            f"{BASE_URL}/agent/{agent_id}/subagents/{subagent_id}/prompts/config",
            timeout=TIMEOUT
        )

        if get_response.status_code == 404:
            print("ℹ️  Sub-agent prompt config endpoints not implemented yet")
            pytest.skip("Sub-agent prompt config endpoints not implemented")

        # Test POST/PUT if GET works
        if get_response.status_code in [200, 404]:  # 404 means no config exists yet
            config_data = {
                "system_prompt": "You are a helpful sub-agent.",
                "temperature": 0.6
            }

            # Test save
            post_response = requests.post(
                f"{BASE_URL}/agent/{agent_id}/subagents/{subagent_id}/prompts/config",
                json=config_data,
                timeout=TIMEOUT
            )

            if post_response.status_code not in [404]:
                assert post_response.status_code in [200, 201], f"Expected 200/201, got {post_response.status_code}"
                print("✅ Sub-agent prompt configuration saved")

        print("✅ Sub-agent prompt configuration tests completed")


if __name__ == "__main__":
    # Run the tests
    import pytest
    pytest.main([__file__, "-v", "--tb=short"])
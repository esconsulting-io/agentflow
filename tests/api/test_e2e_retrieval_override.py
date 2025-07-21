#!/usr/bin/env python3
"""
End-to-End Test for Capability Override and Retrieval Flow

This test validates the complete end-to-end flow for capability overrides,
specifically for enabling retrieval, ensuring that knowledge bases are loaded
at startup and that the override correctly triggers the retrieval tool.

This test is designed to catch the exact issues discovered during debugging:
1. Server failing to start due to errors in startup checks.
2. The `enable_retrieval: true` flag not triggering retrieval.
"""

import asyncio
import httpx
import pytest
import os
import subprocess
import time

# Test Configuration
BASE_URL = "http://localhost:8000"
STARTUP_TIMEOUT = 20  # seconds

# -- Pytest Fixtures to Manage Server Lifecycle --

@pytest.fixture(scope="module")
def server():
    """
    Fixture to start and stop the Uvicorn server for the test module.
    This ensures the server is running before any tests are executed.
    """
    server_process = None
    try:
        # Command to run the server
        command = [
            "python3", "-m", "uvicorn", "main:app",
            "--host", "0.0.0.0", "--port", "8000"
        ]
        
        # Start the server in the correct directory
        project_root = os.path.join(os.path.dirname(__file__), '..', '..')
        
        print(f"\n🚀 Starting server from: {project_root}")
        server_process = subprocess.Popen(command, cwd=project_root, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        
        # Wait for the server to be ready
        start_time = time.time()
        while time.time() - start_time < STARTUP_TIMEOUT:
            try:
                with httpx.Client() as client:
                    response = client.get(BASE_URL)
                    if response.status_code == 200:
                        print("✅ Server started successfully.")
                        break
            except httpx.ConnectError:
                time.sleep(0.5)
        else:
            stdout, stderr = server_process.communicate()
            pytest.fail(
                f"Server failed to start within {STARTUP_TIMEOUT} seconds.\n"
                f"STDOUT:\n{stdout.decode()}\n"
                f"STDERR:\n{stderr.decode()}"
            )
        
        # Yield control to the tests
        yield
        
    finally:
        # Teardown: stop the server
        if server_process:
            print("\n🛑 Stopping server...")
            server_process.terminate()
            server_process.wait()
            print("✅ Server stopped.")

@pytest.fixture
async def async_client():
    """Provides an async httpx client for tests."""
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0) as client:
        yield client

# -- Test Functions --

@pytest.mark.asyncio
async def test_server_health_and_system_info(server, async_client: httpx.AsyncClient):
    """
    Test 1: Validates that the server starts correctly and system is operational.
    """
    print("\n[Test 1] 🔍 Validating server health and system info...")
    
    # Check basic health endpoint
    health_response = await async_client.get("/health")
    assert health_response.status_code == 200, f"Health endpoint failed with {health_response.status_code}: {health_response.text}"
    
    health_data = health_response.json()
    print(f"   💗 Health Status: {health_data.get('status')}")
    assert health_data.get("status") in ["healthy", "degraded"], f"Server health is unhealthy: {health_data}"
    
    # Check system info for knowledge bases
    system_response = await async_client.get("/system/info")
    assert system_response.status_code == 200, f"System info endpoint failed with {system_response.status_code}: {system_response.text}"
    
    system_data = system_response.json()
    print(f"   📊 System Status: {system_data.get('status')}")
    print(f"   📚 Knowledge Bases: {system_data.get('knowledge_bases', {}).get('count', 0)}")
    
    # Verify knowledge bases are loaded (should be > 0 if configured)
    kb_count = system_data.get('knowledge_bases', {}).get('count', 0)
    assert kb_count > 0, "No knowledge bases were loaded - retrieval tests will fail."
    
    print("   ✅ Server health and system info validated successfully.")

@pytest.mark.asyncio
async def test_end_to_end_retrieval_override(server, async_client: httpx.AsyncClient):
    """
    Test 2: Validates the full end-to-end flow of using the `enable_retrieval` override.
    """
    print("\n[Test 2] 🚀 Testing end-to-end retrieval override...")
    
    # Get available agents first
    agents_response = await async_client.get("/agents")
    assert agents_response.status_code == 200, f"Failed to get agents: {agents_response.status_code}"
    agents = agents_response.json()
    assert len(agents) > 0, "No agents available for testing"
    agent_id = agents[0]['id']
    print(f"   Using agent: {agent_id}")
    
    # A) Baseline: Ensure retrieval does NOT run by default
    print("   A) Baseline check (retrieval disabled)...")
    chat_data_no_retrieval = {
        "message": "What is AgentFlow?",
        "stream": False,
        "verbose": True,
        "conversation_id": "test_conv_baseline",
        "message_id": "test_msg_baseline"
    }
    response_no_retrieval = await async_client.post(f"/agent/{agent_id}/chat", json=chat_data_no_retrieval)
    assert response_no_retrieval.status_code == 200
    # The /agent/{agent_id}/chat endpoint returns events in an "events" field
    response_data = response_no_retrieval.json()
    events_no_retrieval = response_data.get("events", [])
    retrieval_events_baseline = [e for e in events_no_retrieval if 'retrieval' in str(e).lower()]
    assert len(retrieval_events_baseline) == 0, "Retrieval ran unexpectedly in baseline check."
    print("      ✅ Correct: Retrieval did not run.")

    # B) Test Override: Ensure retrieval DOES run when overridden
    print("   B) Override check (retrieval enabled)...")
    chat_data_with_retrieval = {
        "message": "What is customer success?",
        "stream": False,
        "verbose": True,
        "enable_retrieval": True,  # The critical override flag
        "conversation_id": "test_conv_override",
        "message_id": "test_msg_override"
    }
    response_with_retrieval = await async_client.post(f"/agent/{agent_id}/chat", json=chat_data_with_retrieval)
    assert response_with_retrieval.status_code == 200, f"Chat with retrieval failed: {response_with_retrieval.text}"
    # The /agent/{agent_id}/chat endpoint returns events in an "events" field
    response_data_with_retrieval = response_with_retrieval.json()
    events_with_retrieval = response_data_with_retrieval.get("events", [])
    
    # This is the key validation
    retrieval_events_override = [e for e in events_with_retrieval if 'retrieval' in str(e).lower()]
    assert len(retrieval_events_override) > 0, "CRITICAL: Retrieval did not run when `enable_retrieval` was true."
    print("      ✅ Correct: Retrieval ran successfully with override.")
    print("🎉 End-to-end test passed!") 
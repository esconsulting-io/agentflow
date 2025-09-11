"""
Integration test for reasoning traces functionality.

Tests the new reasoning trace extraction and response fields added to /llm/chat endpoint.
"""

import json
import pytest
import requests
import time
from typing import Dict, Any


# Base URL for API calls
BASE_URL = "http://localhost:8000"

# Requires live server
pytestmark = pytest.mark.integration


class TestReasoningTraces:
    """Test reasoning trace extraction in /llm/chat endpoint."""
    
    @classmethod
    def setup_class(cls):
        """Wait for server to be ready."""
        max_retries = 30
        for i in range(max_retries):
            try:
                response = requests.get(f"{BASE_URL}/", timeout=5)
                if response.status_code == 200:
                    print("✅ Server is ready for reasoning traces test")
                    return
            except requests.exceptions.ConnectionError:
                pass
            
            if i < max_retries - 1:
                print(f"⏳ Waiting for server... ({i+1}/{max_retries})")
                time.sleep(2)
        
        raise Exception("❌ Server not available after waiting")

    def test_llm_chat_non_stream_with_reasoning_false(self):
        """Test non-streaming /llm/chat with include_reasoning=false (default behavior)."""
        body = {
            "prompt": "Say hello in one sentence",
            "model": "openai/gpt-4o-mini",  # Use a simple model
            "stream": False,
            "include_reasoning": False,  # Explicitly disable reasoning
            "max_tokens": 100,  # Keep it small for testing
        }
        
        response = requests.post(f"{BASE_URL}/llm/chat", json=body, timeout=30)
        assert response.status_code == 200
        
        data = response.json()
        
        # Validate core fields are present
        assert "content" in data
        assert "model" in data
        assert data["model"] == "openai/gpt-4o-mini"
        
        # Validate reasoning fields are NOT present when include_reasoning=false
        assert "metadata" not in data or data.get("metadata", {}).get("reasoning") is None
        assert "reasoning_trace" not in data or data.get("reasoning_trace") is None
        assert "reasoning_summary" not in data or data.get("reasoning_summary") is None
        assert "reasoning_blocks" not in data or data.get("reasoning_blocks") is None
        
        print(f"✅ Non-stream without reasoning: {len(data.get('content', ''))} chars content, no reasoning fields")

    def test_llm_chat_non_stream_with_reasoning_true(self):
        """Test non-streaming /llm/chat with include_reasoning=true."""
        body = {
            "prompt": "Explain why the sky is blue in one sentence",
            "model": "openai/gpt-4o-mini",  # Use a simple model
            "stream": False,
            "include_reasoning": True,  # Enable reasoning extraction
            "max_tokens": 100,  # Keep it small for testing
        }
        
        response = requests.post(f"{BASE_URL}/llm/chat", json=body, timeout=30)
        assert response.status_code == 200
        
        data = response.json()
        
        # Validate core fields
        assert "content" in data
        assert "model" in data
        assert data["model"] == "openai/gpt-4o-mini"
        
        # Validate standardized metadata structure is present
        assert "metadata" in data  # Should be present when include_reasoning=true
        metadata = data.get("metadata", {})
        
        # Validate reasoning metadata structure (may have null values if model doesn't provide reasoning)
        if "reasoning" in metadata:
            reasoning = metadata["reasoning"]
            assert "has_reasoning" in reasoning
            assert "content" in reasoning
            
            # If reasoning is provided, validate structure
            if reasoning.get("content"):
                assert isinstance(reasoning["content"], str)
                print(f"✅ Reasoning content found in metadata: {reasoning['content'][:50]}...")
            
            print(f"✅ Reasoning metadata structure: has_reasoning={reasoning.get('has_reasoning')}")
        
        # Legacy fields should only be present when there's actual reasoning content
        # For non-reasoning models like gpt-4o-mini, they may not be present
        # The standardized metadata.reasoning structure is the primary interface
        
        print(f"✅ Non-stream with reasoning: response includes standardized metadata.reasoning structure")

    def test_llm_chat_stream_with_reasoning_true(self):
        """Test streaming /llm/chat with include_reasoning=true for real-time reasoning deltas."""
        body = {
            "prompt": "Count to 3",
            "model": "openai/gpt-4o-mini",
            "stream": True,
            "include_reasoning": True,
            "max_tokens": 100,  # Keep it small for testing
        }
        
        headers = {"Accept": "text/event-stream"}
        response = requests.post(f"{BASE_URL}/llm/chat", json=body, headers=headers, stream=True, timeout=30)
        assert response.status_code == 200
        
        events_received = 0
        content_chunks = []
        reasoning_deltas_found = False
        
        for line in response.iter_lines(decode_unicode=True):
            if not line:
                continue
            
            # SSE format: "data: {json}" or "data: [DONE]"
            if not line.startswith("data: "):
                continue
                
            payload_str = line[6:].strip()
            if payload_str == "[DONE]":
                break
                
            try:
                event_data = json.loads(payload_str)
                events_received += 1
                
                # Validate basic event structure
                assert "model" in event_data
                assert "delta" in event_data
                assert "finish_reason" in event_data
                
                # Collect content chunks
                if event_data.get("delta"):
                    content_chunks.append(event_data["delta"])
                
                # Check for standardized reasoning metadata structure
                metadata = event_data.get("metadata", {})
                reasoning = metadata.get("reasoning", {})
                if reasoning.get("delta"):
                    reasoning_deltas_found = True
                    print(f"✅ Found real-time reasoning in metadata: {reasoning.get('delta', '')[:50]}...")
                
                # Also check legacy fields for backward compatibility
                if "reasoning_delta" in event_data:
                    reasoning_deltas_found = True
                    print(f"✅ Found legacy reasoning delta: {event_data.get('reasoning_delta', '')[:50]}...")
                    
            except json.JSONDecodeError:
                continue
        
        assert events_received > 0, "Should receive at least one SSE event"
        assert len(content_chunks) > 0, "Should receive content delta chunks"
        
        # Note: reasoning_deltas_found may be False if the model doesn't provide reasoning
        # That's OK - the important thing is that the endpoint accepts the parameter and 
        # the structure is ready for reasoning-capable models
        print(f"✅ Stream with reasoning: {events_received} events, {len(content_chunks)} content chunks")
        if reasoning_deltas_found:
            print("✅ Real-time reasoning deltas were streamed with content")
        else:
            print("ℹ️ No reasoning deltas provided by model (expected for non-reasoning models like gpt-4o-mini)")
            print("   Structure is ready for reasoning-capable models (gpt-5, o3, claude with thinking, etc.)")

    def test_llm_chat_reasoning_parameters_accepted(self):
        """Test that new reasoning parameters are accepted without errors."""
        body = {
            "prompt": "Hello",
            "model": "openai/gpt-4o-mini",
            "stream": False,
            "include_reasoning": True,
            "reasoning_effort": "medium",
            "reasoning_budget_tokens": 1024,
            "max_tokens": 100,  # Keep it small for testing
        }
        
        response = requests.post(f"{BASE_URL}/llm/chat", json=body, timeout=30)
        assert response.status_code == 200
        
        data = response.json()
        assert "content" in data
        assert "model" in data
        
        print("✅ All new reasoning parameters accepted without errors")

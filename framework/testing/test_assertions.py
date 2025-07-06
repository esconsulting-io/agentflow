"""
Custom test assertions for agentflow testing.

This module provides domain-specific assertions that make tests
more readable and provide better error messages.
"""

from typing import List, Dict, Any


class TestAssertions:
    """Custom assertions for testing agent framework components."""
    
    @staticmethod
    def assert_chunks_received(chunks: List[Dict], expected_types: List[str]):
        """Assert that specific chunk types were received."""
        received_types = [chunk.get('type', 'unknown') for chunk in chunks]
        
        for expected_type in expected_types:
            assert expected_type in received_types, (
                f"Expected chunk type '{expected_type}' not found. "
                f"Received types: {received_types}"
            )
    
    @staticmethod
    def assert_tools_called(chunks: List[Dict], expected_tools: List[str]):
        """Assert that specific tools were called during execution."""
        tool_calls = []
        for chunk in chunks:
            if chunk.get('type') == 'tool_call':
                tool_name = chunk.get('content', {}).get('tool_name')
                if tool_name:
                    tool_calls.append(tool_name)
        
        for expected_tool in expected_tools:
            assert expected_tool in tool_calls, (
                f"Expected tool '{expected_tool}' was not called. "
                f"Tools called: {tool_calls}"
            )
    
    @staticmethod
    def assert_streaming_behavior(chunks: List[Dict]):
        """Assert that chunks demonstrate proper streaming behavior."""
        assert len(chunks) > 1, (
            f"Expected multiple chunks for streaming, got {len(chunks)}"
        )
        
        # Check for start and end events
        start_events = [c for c in chunks if c.get('type') == 'start']
        end_events = [c for c in chunks if c.get('type') == 'end']
        
        assert len(start_events) >= 1, "Expected at least one start event"
        assert len(end_events) >= 1, "Expected at least one end event"
    
    @staticmethod
    def assert_agent_response(chunks: List[Dict], min_chunks: int = 0):
        """Assert that agent provided a proper response."""
        assert len(chunks) >= min_chunks, (
            f"Expected at least {min_chunks} chunks, got {len(chunks)}"
        )
        
        # Check for content in chunks
        content_chunks = [c for c in chunks if c.get('content')]
        assert len(content_chunks) > 0, "Expected at least one chunk with content"
        
        # Check for final result
        end_chunks = [c for c in chunks if c.get('type') == 'end']
        if end_chunks:
            final_chunk = end_chunks[-1]
            assert 'result' in final_chunk, "Expected 'result' in final chunk"
            assert final_chunk['result'], "Expected non-empty result" 
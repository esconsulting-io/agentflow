"""
Custom test assertions for agentflow testing.

This module provides domain-specific assertions that make tests
more readable and provide better error messages.
"""

import pytest

# Mark all tests in this module
pytestmark = [pytest.mark.medium, pytest.mark.streaming]


class TestAssertions:
    """Custom assertions for testing agent framework components."""

    @staticmethod
    def assert_chunks_received(chunks: list[dict], expected_types: list[str]):
        """Assert that specific chunk types were received."""
        received_types = [chunk.get("type", "unknown") for chunk in chunks]

        for expected_type in expected_types:
            assert expected_type in received_types, (
                f"Expected chunk type '{expected_type}' not found. Received types: {received_types}"
            )

    @staticmethod
    def assert_tools_called(chunks: list[dict], expected_tools: list[str]):
        """Assert that specific tools were called during execution."""
        tool_calls = []
        for chunk in chunks:
            if chunk.get("type") == "tool_call":
                tool_name = chunk.get("content", {}).get("tool_name")
                if tool_name:
                    tool_calls.append(tool_name)

        for expected_tool in expected_tools:
            assert expected_tool in tool_calls, (
                f"Expected tool '{expected_tool}' was not called. Tools called: {tool_calls}"
            )

    @staticmethod
    def assert_streaming_behavior(chunks: list[dict]):
        """Assert that chunks demonstrate proper streaming behavior."""
        assert len(chunks) > 1, f"Expected multiple chunks for streaming, got {len(chunks)}"

        # Check for start and end events
        start_events = [c for c in chunks if c.get("type") == "start"]
        end_events = [c for c in chunks if c.get("type") == "end"]

        assert len(start_events) >= 1, "Expected at least one start event"
        assert len(end_events) >= 1, "Expected at least one end event"

    @staticmethod
    def assert_agent_response(chunks: list[dict], min_chunks: int = 0):
        """Assert that agent provided a proper response."""
        assert len(chunks) >= min_chunks, f"Expected at least {min_chunks} chunks, got {len(chunks)}"

        # Check for content in chunks
        content_chunks = [c for c in chunks if c.get("content")]
        assert len(content_chunks) > 0, "Expected at least one chunk with content"

        # Check for final result
        end_chunks = [c for c in chunks if c.get("type") == "end"]
        if end_chunks:
            final_chunk = end_chunks[-1]
            assert "result" in final_chunk, "Expected 'result' in final chunk"
            assert final_chunk["result"], "Expected non-empty result"


def test_assert_chunks_received_success_case():
    chunks = [{"type": "start"}, {"type": "delta"}, {"type": "end"}]
    TestAssertions.assert_chunks_received(chunks, ["start", "end"])


def test_assert_tools_called_success_case():
    chunks = [
        {"type": "tool_call", "content": {"tool_name": "calculator"}},
        {"type": "delta", "content": "done"},
    ]
    TestAssertions.assert_tools_called(chunks, ["calculator"])


def test_assert_streaming_behavior_success_case():
    chunks = [{"type": "start"}, {"type": "delta", "content": "x"}, {"type": "end"}]
    TestAssertions.assert_streaming_behavior(chunks)


def test_assert_agent_response_success_case():
    chunks = [
        {"type": "delta", "content": "hello"},
        {"type": "end", "result": "ok"},
    ]
    TestAssertions.assert_agent_response(chunks, min_chunks=1)

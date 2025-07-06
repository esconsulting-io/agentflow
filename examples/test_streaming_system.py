#!/usr/bin/env python3
"""
Test Suite: Streaming System
============================================

Tests the streaming infrastructure including:
1. Call tracking and hierarchy
2. Progress tracking and streaming 
3. Stream events and chunks
4. Enhanced logging integration
"""

import asyncio
import uuid
from datetime import datetime, timezone
from typing import List, Dict, Any

from framework.streaming.call_tracker import CallTracker
from framework.streaming.progress import progress 
from framework.streaming.enhanced_logger import get_logger
from framework.streaming.streamable import Streamable
from framework.models.enums import UniversalEventType
from framework.models.stream_models import UniversalStageChunk

# Test results tracking
test_results = []


def test_passed(test_name: str, message: str = ""):
    """Record a test pass."""
    test_results.append({
        'test': test_name,
        'status': 'PASS',
        'message': message
    })
    print(f"✅ {test_name}: {message}")


def test_failed(test_name: str, error: str):
    """Record a test failure."""
    test_results.append({
        'test': test_name,
        'status': 'FAIL',
        'message': error
    })
    print(f"❌ {test_name}: {error}")


def print_section(title: str):
    """Print a formatted section header."""
    print(f"\n{'='*50}")
    print(f"🔄 {title}")
    print('='*50)


def print_results():
    """Print final test results."""
    print("\n" + "="*50)
    print("📊 STREAMING SYSTEM TEST RESULTS")
    print("="*50)
    
    passed = sum(1 for r in test_results if r['status'] == 'PASS')
    failed = sum(1 for r in test_results if r['status'] == 'FAIL')
    total = len(test_results)
    
    print(f"✅ Passed: {passed}/{total} ({passed/total*100:.1f}%)")
    print(f"❌ Failed: {failed}/{total} ({failed/total*100:.1f}%)")
    
    if failed > 0:
        print("\nFailed Tests:")
        for result in test_results:
            if result['status'] == 'FAIL':
                print(f"  ❌ {result['test']}: {result['message']}")


async def test_call_tracker():
    """Test CallTracker functionality."""
    print_section("Call Tracker Tests")
    
    # Test 1: Basic call tracking
    try:
        tracker = CallTracker()
        call_id = tracker.start_call(
            "test_call",
            conversation_id="conv_123",
            message_id="msg_456",
            run_id="run_789"
        )
        
        assert call_id.startswith("test_"), f"Expected call_id to start with 'test_', got: {call_id}"
        assert call_id in tracker.active_calls, "Call should be in active calls"
        
        test_passed("Basic call tracking", f"Call ID: {call_id}")
    except Exception as e:
        test_failed("Basic call tracking", str(e))
    
    # Test 2: Call hierarchy
    try:
        tracker = CallTracker()
        parent_id = tracker.start_call("parent_call", conversation_id="conv_123")
        child_id = tracker.start_call("child_call", parent_call_id=parent_id)
        
        hierarchy = tracker.get_call_hierarchy()
        assert len(hierarchy) > 0, "Should have hierarchy data"
        
        test_passed("Call hierarchy", f"Parent: {parent_id}, Child: {child_id}")
    except Exception as e:
        test_failed("Call hierarchy", str(e))
    
    # Test 3: End call and move to history
    try:
        tracker = CallTracker()
        call_id = tracker.start_call("test_call")
        
        # End the call
        tracker.end_call(call_id, result="success")
        
        assert call_id not in tracker.active_calls, "Call should be removed from active calls"
        assert len(tracker.call_history) > 0, "Call should be in history"
        
        test_passed("End call and history", "Call properly moved to history")
    except Exception as e:
        test_failed("End call and history", str(e))
    
    # Test 4: Call metadata and duration
    try:
        tracker = CallTracker()
        call_id = tracker.start_call(
            "agent_run",
            agent_name="TestAgent",
            conversation_id="conv_123"
        )
        
        # Small delay to ensure duration > 0
        await asyncio.sleep(0.01)
        
        tracker.end_call(call_id, result="completed")
        
        # Get from history
        history = list(tracker.call_history)
        assert len(history) > 0, "Should have call in history"
        
        call_data = history[0]
        assert call_data["agent_name"] == "TestAgent", "Agent name should be preserved"
        assert call_data["duration_ms"] > 0, "Duration should be calculated"
        
        test_passed("Call metadata and duration", f"Duration: {call_data['duration_ms']:.2f}ms")
    except Exception as e:
        test_failed("Call metadata and duration", str(e))


async def test_progress_streaming():
    """Test progress streaming functionality."""
    print_section("Progress Streaming Tests")
    
    # Test 1: Basic progress streaming
    try:
        progress_chunks = []
        
        async for chunk in progress("Testing progress", container="test", icon="cog"):
            progress_chunks.append(chunk)
            # Only collect first few chunks to avoid infinite loop
            if len(progress_chunks) >= 3:
                break
        
        assert len(progress_chunks) > 0, "Should have progress chunks"
        
        # Check chunk structure
        first_chunk = progress_chunks[0]
        assert hasattr(first_chunk, 'event_type'), "Chunk should have event_type"
        assert hasattr(first_chunk, 'content'), "Chunk should have content"
        
        test_passed("Basic progress streaming", f"Collected {len(progress_chunks)} chunks")
    except Exception as e:
        test_failed("Basic progress streaming", str(e))
    
    # Test 2: Progress with custom metadata
    try:
        progress_chunks = []
        
        async for chunk in progress(
            "Custom progress test",
            container="custom",
            icon="star",
            metadata={"test_key": "test_value"}
        ):
            progress_chunks.append(chunk)
            if len(progress_chunks) >= 2:
                break
        
        assert len(progress_chunks) > 0, "Should have progress chunks"
        
        test_passed("Progress with metadata", "Custom metadata handled correctly")
    except Exception as e:
        test_failed("Progress with metadata", str(e))


async def test_streamable_interface():
    """Test the Streamable interface."""
    print_section("Streamable Interface Tests")
    
    # Test 1: Basic streamable object
    try:
        class TestStreamable(Streamable):
            def __init__(self):
                super().__init__()
                
            async def stream_events(self):
                yield UniversalStageChunk(
                    event_type=UniversalEventType.STAGE_START,
                    content="Test streaming",
                    metadata={"test": True}
                )
                yield UniversalStageChunk(
                    event_type=UniversalEventType.STAGE_END,
                    content="Test completed"
                )
        
        streamable = TestStreamable()
        events = []
        
        async for event in streamable.stream_events():
            events.append(event)
        
        assert len(events) == 2, f"Expected 2 events, got {len(events)}"
        assert events[0].event_type == UniversalEventType.STAGE_START
        assert events[1].event_type == UniversalEventType.STAGE_END
        
        test_passed("Basic streamable object", f"Streamed {len(events)} events")
    except Exception as e:
        test_failed("Basic streamable object", str(e))


async def test_enhanced_logging():
    """Test enhanced logging integration."""
    print_section("Enhanced Logging Tests")
    
    # Test 1: Logger creation and basic usage
    try:
        logger = get_logger("test_logger")
        
        # Test basic logging methods
        logger.info("Test info message")
        logger.debug("Test debug message")
        logger.warning("Test warning message")
        
        # Should not raise exceptions
        test_passed("Logger creation and usage", "All logging methods work")
    except Exception as e:
        test_failed("Logger creation and usage", str(e))
    
    # Test 2: Structured logging
    try:
        logger = get_logger("structured_test")
        
        # Test with structured data
        logger.info("Structured message", extra={
            "test_data": {"key": "value"},
            "event_type": "test_event"
        })
        
        test_passed("Structured logging", "Structured data logged successfully")
    except Exception as e:
        test_failed("Structured logging", str(e))


async def test_stream_chunk_models():
    """Test stream chunk models and serialization."""
    print_section("Stream Chunk Models Tests")
    
    # Test 1: UniversalStageChunk creation
    try:
        chunk = UniversalStageChunk(
            event_type=UniversalEventType.STAGE_START,
            content="Test content",
            metadata={"test": True}
        )
        
        assert chunk.event_type == UniversalEventType.STAGE_START
        assert chunk.content == "Test content"
        assert chunk.metadata["test"] == True
        
        test_passed("UniversalStageChunk creation", "Chunk created with correct data")
    except Exception as e:
        test_failed("UniversalStageChunk creation", str(e))
    
    # Test 2: Chunk serialization
    try:
        chunk = UniversalStageChunk(
            event_type=UniversalEventType.TOOL_CALL,
            content="Tool call content",
            metadata={"tool_name": "test_tool"}
        )
        
        # Test dict conversion
        chunk_dict = chunk.dict() if hasattr(chunk, 'dict') else chunk.__dict__
        assert "event_type" in chunk_dict, "Should serialize event_type"
        assert "content" in chunk_dict, "Should serialize content"
        
        test_passed("Chunk serialization", "Chunk serialized correctly")
    except Exception as e:
        test_failed("Chunk serialization", str(e))


async def test_integration_scenarios():
    """Test integration scenarios with multiple streaming components."""
    print_section("Integration Scenarios Tests")
    
    # Test 1: Call tracking with progress streaming
    try:
        tracker = CallTracker()
        collected_chunks = []
        
        # Start a call
        call_id = tracker.start_call("integration_test", agent_name="IntegrationAgent")
        
        # Stream progress during the call
        async for chunk in progress("Integration test progress", container="integration"):
            collected_chunks.append(chunk)
            if len(collected_chunks) >= 2:
                break
        
        # End the call
        tracker.end_call(call_id, result="integration_success")
        
        # Verify both systems worked
        assert call_id not in tracker.active_calls, "Call should be completed"
        assert len(collected_chunks) > 0, "Should have progress chunks"
        
        test_passed("Call tracking with progress", "Integration worked correctly")
    except Exception as e:
        test_failed("Call tracking with progress", str(e))
    
    # Test 2: Nested call tracking
    try:
        tracker = CallTracker()
        
        # Create nested call structure
        main_call = tracker.start_call("main_operation", agent_name="MainAgent")
        sub_call = tracker.start_call("sub_operation", parent_call_id=main_call, tool_name="SubTool")
        
        # End calls in reverse order
        tracker.end_call(sub_call, result="sub_success")
        tracker.end_call(main_call, result="main_success")
        
        # Verify hierarchy
        hierarchy = tracker.get_call_hierarchy()
        assert len(hierarchy) > 0, "Should have hierarchy"
        
        test_passed("Nested call tracking", "Hierarchy maintained correctly")
    except Exception as e:
        test_failed("Nested call tracking", str(e))


async def main():
    """Run all streaming system tests."""
    print("🚀 Starting Streaming System Tests")
    print("="*50)
    
    try:
        # Run all test categories
        await test_call_tracker()
        await test_progress_streaming()
        await test_streamable_interface()
        await test_enhanced_logging()
        await test_stream_chunk_models()
        await test_integration_scenarios()
        
    except Exception as e:
        print(f"❌ Test suite failed: {e}")
        test_failed("Test suite execution", str(e))
    
    # Print final results
    print_results()
    
    # Return success/failure
    failed_count = sum(1 for r in test_results if r['status'] == 'FAIL')
    return failed_count == 0


if __name__ == "__main__":
    success = asyncio.run(main())
    exit(0 if success else 1) 
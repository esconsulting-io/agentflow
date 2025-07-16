#!/usr/bin/env python3
"""
Core Cancellation Module Unit Tests

This test suite validates the core cancellation functionality at the module level,
testing the internal components without requiring a running HTTP server.

Key Components Tested:
1. Active call registration and deregistration
2. Cancellation token management
3. OperationCancelled exception handling
4. Concurrent access to the cancellation registry
5. Edge cases and error conditions
6. Memory cleanup and resource management
"""

import pytest
import asyncio
import uuid
import time
from unittest.mock import Mock, patch
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

# Import the cancellation module
from framework.cancellation import (
    register_call,
    deregister_call,
    cancel_call,
    cancel_all_calls,
    get_active_calls,
    is_call_cancelled,
    OperationCancelled,
    ACTIVE_CALLS
)

class TestCancellationCore:
    """Unit tests for core cancellation functionality."""
    
    def setup_method(self):
        """Set up test environment before each test."""
        # Clear any existing active calls
        ACTIVE_CALLS.clear()
    
    def teardown_method(self):
        """Clean up after each test."""
        # Clear active calls to avoid interference between tests
        ACTIVE_CALLS.clear()
    
    @pytest.mark.asyncio
    async def test_register_call(self):
        """Test call registration functionality."""
        call_id = "test-call-123"
        
        # Register a call
        token = await register_call(call_id)
        
        # Verify token is an asyncio.Event
        assert isinstance(token, asyncio.Event)
        assert not token.is_set()  # Should start unset
        
        # Verify call is in active registry
        assert call_id in ACTIVE_CALLS
        assert ACTIVE_CALLS[call_id] is token
        
        # Verify it appears in active calls list
        active_calls = get_active_calls()
        assert call_id in active_calls
    
    @pytest.mark.asyncio
    async def test_deregister_call(self):
        """Test call deregistration functionality."""
        call_id = "test-call-456"
        
        # Register a call first
        await register_call(call_id)
        assert call_id in ACTIVE_CALLS
        
        # Deregister the call
        result = await deregister_call(call_id)
        
        # Verify successful deregistration
        assert result is True
        assert call_id not in ACTIVE_CALLS
        
        # Verify it doesn't appear in active calls list
        active_calls = get_active_calls()
        assert call_id not in active_calls
        
        # Test deregistering non-existent call
        result = await deregister_call("non-existent-call")
        assert result is False
    
    @pytest.mark.asyncio
    async def test_cancel_call(self):
        """Test call cancellation functionality."""
        call_id = "test-call-789"
        
        # Register a call
        token = await register_call(call_id)
        assert not token.is_set()
        
        # Cancel the call
        result = await cancel_call(call_id)
        
        # Verify successful cancellation
        assert result is True
        assert token.is_set()  # Token should now be set
        
        # Verify is_call_cancelled returns True
        assert is_call_cancelled(call_id) is True
        
        # Test cancelling non-existent call
        result = await cancel_call("non-existent-call")
        assert result is False
    
    @pytest.mark.asyncio
    async def test_cancel_all_calls(self):
        """Test cancelling all active calls."""
        # Register multiple calls
        call_ids = ["call-1", "call-2", "call-3"]
        tokens = {}
        
        for call_id in call_ids:
            tokens[call_id] = await register_call(call_id)
            assert not tokens[call_id].is_set()
        
        # Cancel all calls
        cancelled_calls = await cancel_all_calls()
        
        # Verify all calls were cancelled
        assert set(cancelled_calls) == set(call_ids)
        
        # Verify all tokens are set
        for call_id in call_ids:
            assert tokens[call_id].is_set()
            assert is_call_cancelled(call_id) is True
        
        # Test cancel all with no active calls
        ACTIVE_CALLS.clear()
        cancelled_calls = await cancel_all_calls()
        assert cancelled_calls == []
    
    @pytest.mark.asyncio
    async def test_get_active_calls(self):
        """Test getting list of active calls."""
        # Initially should be empty
        active_calls = get_active_calls()
        assert active_calls == []
        
        # Register some calls
        call_ids = ["active-1", "active-2", "active-3"]
        for call_id in call_ids:
            await register_call(call_id)
        
        # Verify all appear in active calls
        active_calls = get_active_calls()
        assert set(active_calls) == set(call_ids)
        
        # Deregister one call
        await deregister_call("active-2")
        active_calls = get_active_calls()
        expected = ["active-1", "active-3"]
        assert set(active_calls) == set(expected)
    
    @pytest.mark.asyncio
    async def test_is_call_cancelled(self):
        """Test checking if a call is cancelled."""
        call_id = "test-cancelled-check"
        
        # Non-existent call should return False
        assert is_call_cancelled("non-existent") is False
        
        # Register a call - should not be cancelled initially
        await register_call(call_id)
        assert is_call_cancelled(call_id) is False
        
        # Cancel the call - should now be cancelled
        await cancel_call(call_id)
        assert is_call_cancelled(call_id) is True
    
    def test_operation_cancelled_exception(self):
        """Test OperationCancelled exception functionality."""
        call_id = "test-exception-call"
        
        # Create exception
        exception = OperationCancelled(call_id)
        
        # Verify properties
        assert exception.call_id == call_id
        assert str(exception) == f"Operation {call_id} was cancelled"
        assert isinstance(exception, Exception)
    
    @pytest.mark.asyncio
    async def test_concurrent_access(self):
        """Test concurrent access to cancellation registry."""
        num_calls = 10
        call_ids = [f"concurrent-call-{i}" for i in range(num_calls)]
        
        async def register_and_cancel(call_id):
            """Register and then cancel a call."""
            token = await register_call(call_id)
            await asyncio.sleep(0.01)  # Small delay to test concurrency
            result = await cancel_call(call_id)
            return call_id, token, result
        
        # Run concurrent operations
        tasks = [register_and_cancel(call_id) for call_id in call_ids]
        results = await asyncio.gather(*tasks)
        
        # Verify all operations succeeded
        for call_id, token, cancel_result in results:
            assert isinstance(token, asyncio.Event)
            assert token.is_set()  # Should be cancelled
            assert cancel_result is True
            assert is_call_cancelled(call_id) is True
    
    @pytest.mark.asyncio
    async def test_memory_cleanup(self):
        """Test that deregistration properly cleans up memory."""
        import gc
        
        # Register many calls
        call_ids = [f"cleanup-test-{i}" for i in range(100)]
        tokens = []
        
        for call_id in call_ids:
            token = await register_call(call_id)
            tokens.append(token)
        
        # Verify they're all registered
        assert len(ACTIVE_CALLS) == 100
        
        # Deregister all calls
        for call_id in call_ids:
            await deregister_call(call_id)
        
        # Verify registry is empty
        assert len(ACTIVE_CALLS) == 0
        
        # Force garbage collection
        gc.collect()
        
        # Verify tokens are still accessible (they were stored in local variable)
        assert len(tokens) == 100
        for token in tokens:
            assert isinstance(token, asyncio.Event)
    
    @pytest.mark.asyncio
    async def test_duplicate_registration(self):
        """Test behavior when registering the same call ID multiple times."""
        call_id = "duplicate-test"
        
        # Register the same call ID twice
        token1 = await register_call(call_id)
        token2 = await register_call(call_id)
        
        # Second registration should overwrite the first
        assert token1 is not token2
        assert ACTIVE_CALLS[call_id] is token2
        
        # Cancelling should affect the current token
        await cancel_call(call_id)
        assert not token1.is_set()  # Old token unaffected
        assert token2.is_set()      # Current token affected
    
    @pytest.mark.asyncio
    async def test_edge_cases(self):
        """Test various edge cases and unusual inputs."""
        # Empty call ID
        token = await register_call("")
        assert isinstance(token, asyncio.Event)
        assert "" in ACTIVE_CALLS
        
        # Very long call ID
        long_id = "x" * 1000
        token = await register_call(long_id)
        assert isinstance(token, asyncio.Event)
        assert long_id in ACTIVE_CALLS
        
        # Special characters in call ID
        special_id = "call-with-special-chars-!@#$%^&*()"
        token = await register_call(special_id)
        assert isinstance(token, asyncio.Event)
        assert special_id in ACTIVE_CALLS
        
        # UUID-style call ID
        uuid_id = str(uuid.uuid4())
        token = await register_call(uuid_id)
        assert isinstance(token, asyncio.Event)
        assert uuid_id in ACTIVE_CALLS
    
    @pytest.mark.asyncio
    async def test_performance(self):
        """Test performance of cancellation operations."""
        num_operations = 1000
        
        # Test registration performance
        start_time = time.time()
        call_ids = []
        for i in range(num_operations):
            call_id = f"perf-test-{i}"
            call_ids.append(call_id)
            await register_call(call_id)
        registration_time = time.time() - start_time
        
        # Test cancellation performance
        start_time = time.time()
        for call_id in call_ids:
            await cancel_call(call_id)
        cancellation_time = time.time() - start_time
        
        # Test deregistration performance
        start_time = time.time()
        for call_id in call_ids:
            await deregister_call(call_id)
        deregistration_time = time.time() - start_time
        
        # Performance assertions (these are quite generous)
        assert registration_time < 5.0    # Should complete in under 5 seconds
        assert cancellation_time < 5.0    # Should complete in under 5 seconds  
        assert deregistration_time < 5.0  # Should complete in under 5 seconds
        
        print(f"Performance results:")
        print(f"  Registration: {registration_time:.3f}s ({num_operations/registration_time:.0f} ops/sec)")
        print(f"  Cancellation: {cancellation_time:.3f}s ({num_operations/cancellation_time:.0f} ops/sec)")
        print(f"  Deregistration: {deregistration_time:.3f}s ({num_operations/deregistration_time:.0f} ops/sec)")

# ========================================
# INTEGRATION TESTS
# ========================================

class TestCancellationIntegration:
    """Integration tests for cancellation with other components."""
    
    def setup_method(self):
        """Set up test environment."""
        ACTIVE_CALLS.clear()
    
    def teardown_method(self):
        """Clean up after tests."""
        ACTIVE_CALLS.clear()
    
    @pytest.mark.asyncio
    async def test_cancellation_workflow(self):
        """Test complete cancellation workflow."""
        call_id = "workflow-test"
        
        # 1. Register call
        token = await register_call(call_id)
        assert not token.is_set()
        assert call_id in get_active_calls()
        
        # 2. Simulate some work being done
        await asyncio.sleep(0.01)
        
        # 3. Check if cancelled (should be false)
        assert not is_call_cancelled(call_id)
        
        # 4. Cancel the call
        result = await cancel_call(call_id)
        assert result is True
        assert token.is_set()
        
        # 5. Check if cancelled (should be true)
        assert is_call_cancelled(call_id)
        
        # 6. Deregister call
        result = await deregister_call(call_id)
        assert result is True
        assert call_id not in get_active_calls()
    
    @pytest.mark.asyncio
    async def test_multiple_call_lifecycle(self):
        """Test lifecycle of multiple calls."""
        # Create multiple calls
        calls = {
            "call-1": await register_call("call-1"),
            "call-2": await register_call("call-2"), 
            "call-3": await register_call("call-3")
        }
        
        # Verify all are active
        active = get_active_calls()
        assert len(active) == 3
        assert set(active) == set(calls.keys())
        
        # Cancel one specific call
        await cancel_call("call-2")
        assert is_call_cancelled("call-2")
        assert not is_call_cancelled("call-1")
        assert not is_call_cancelled("call-3")
        
        # Cancel all remaining calls
        cancelled = await cancel_all_calls()
        assert set(cancelled) == {"call-1", "call-2", "call-3"}  # All calls that existed
        
        # Verify all are cancelled
        for call_id in calls:
            assert is_call_cancelled(call_id)
        
        # Clean up
        for call_id in calls:
            await deregister_call(call_id)
        
        assert len(get_active_calls()) == 0

# ========================================
# TEST RUNNER
# ========================================

if __name__ == "__main__":
    # Run tests with pytest
    import sys
    pytest.main([__file__, "-v", "-s"] + sys.argv[1:]) 
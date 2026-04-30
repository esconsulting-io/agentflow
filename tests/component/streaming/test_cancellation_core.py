"""
Core Cancellation Module Unit Tests

Tests register, cancel, cancel_all, and concurrent access to the
cancellation registry.
"""

import asyncio

import pytest

from framework.cancellation import (
    ACTIVE_CALLS,
    OperationCancelled,
    cancel_all_calls,
    cancel_call,
    deregister_call,
    get_active_calls,
    is_call_cancelled,
    register_call,
)

pytestmark = [pytest.mark.core, pytest.mark.slow]


class TestCancellationCore:
    """Unit tests for core cancellation functionality."""

    def setup_method(self):
        ACTIVE_CALLS.clear()

    def teardown_method(self):
        ACTIVE_CALLS.clear()

    @pytest.mark.asyncio
    async def test_register_and_deregister_call(self):
        """Test call registration and deregistration."""
        call_id = "test-call-123"

        token = await register_call(call_id)
        assert isinstance(token, asyncio.Event)
        assert not token.is_set()
        assert call_id in ACTIVE_CALLS
        assert call_id in await get_active_calls()

        result = await deregister_call(call_id)
        assert result is True
        assert call_id not in ACTIVE_CALLS
        assert await deregister_call("non-existent-call") is False

    @pytest.mark.asyncio
    async def test_register_call_rejects_duplicate_active_id(self):
        """A second active call with the same ID must not replace the first token."""
        call_id = "test-call-duplicate"

        token = await register_call(call_id)

        with pytest.raises(ValueError, match="Call already registered"):
            await register_call(call_id)

        assert ACTIVE_CALLS[call_id].token is token

    @pytest.mark.asyncio
    async def test_cancel_call(self):
        """Test call cancellation sets the token and is_call_cancelled returns True."""
        call_id = "test-call-789"

        token = await register_call(call_id)
        assert not token.is_set()
        assert await is_call_cancelled(call_id) is False

        result = await cancel_call(call_id)
        assert result is True
        assert token.is_set()
        assert await is_call_cancelled(call_id) is True

        assert await cancel_call("non-existent-call") is False
        assert await is_call_cancelled("non-existent") is False

    @pytest.mark.asyncio
    async def test_cancel_all_calls(self):
        """Test cancelling all active calls."""
        call_ids = ["call-1", "call-2", "call-3"]
        tokens = {}

        for call_id in call_ids:
            tokens[call_id] = await register_call(call_id)

        cancelled_calls = await cancel_all_calls()
        assert set(cancelled_calls) == set(call_ids)

        for call_id in call_ids:
            assert tokens[call_id].is_set()
            assert await is_call_cancelled(call_id) is True

        ACTIVE_CALLS.clear()
        assert await cancel_all_calls() == []

    @pytest.mark.asyncio
    async def test_concurrent_access(self):
        """Test concurrent register-then-cancel operations don't corrupt state."""
        num_calls = 10
        call_ids = [f"concurrent-call-{i}" for i in range(num_calls)]

        async def register_and_cancel(call_id):
            token = await register_call(call_id)
            await asyncio.sleep(0.01)
            result = await cancel_call(call_id)
            return call_id, token, result

        results = await asyncio.gather(*[register_and_cancel(cid) for cid in call_ids])

        for _call_id, token, cancel_result in results:
            assert isinstance(token, asyncio.Event)
            assert token.is_set()
            assert cancel_result is True

    def test_operation_cancelled_exception(self):
        """Test OperationCancelled exception properties."""
        call_id = "test-exception-call"
        exception = OperationCancelled(call_id)

        assert exception.call_id == call_id
        assert str(exception) == f"Operation {call_id} was cancelled"
        assert isinstance(exception, Exception)

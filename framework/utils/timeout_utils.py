"""
Timeout utilities for threadpool operations.

This module provides centralized timeout handling for all async operations
that use threadpools, ensuring production resilience.
"""

import asyncio
from collections.abc import Callable
from concurrent.futures import Executor
import functools
from typing import TypeVar

from framework.exceptions import ToolError

T = TypeVar("T")

# Default timeouts (in seconds)
DEFAULT_TIMEOUTS = {
    "salesforce_api": 30,
    "knowledge_embedding": 600,
    "knowledge_reranking": 120,
    "file_operations": 30,
    "model_inference": 300,
    "general": 60,
}


async def run_with_timeout(
    func: Callable[..., T],
    *args,
    timeout: float | None = None,
    timeout_type: str = "general",
    wrap_errors: bool = True,
    _executor: Executor | None = None,
    **kwargs,
) -> T:
    """
    Run a function in threadpool with timeout.

    Args:
        func: Function to execute
        timeout: Custom timeout in seconds (overrides timeout_type)
        timeout_type: Type of operation for default timeout
        _executor: Executor for the sync branch. ``None`` uses the asyncio
            default executor (the historical behavior for I/O callers). The
            secure-tool path passes its own dedicated, bounded executor so a
            sandbox storm can't starve the shared default pool — and the
            default pool can't starve sandboxed tools.
        *args, **kwargs: Arguments for func

    Returns:
        Result of func execution

    Raises:
        ToolError: If timeout occurs or execution fails
    """
    if timeout is None:
        timeout = DEFAULT_TIMEOUTS.get(timeout_type, DEFAULT_TIMEOUTS["general"])

    try:
        # Check if func is async (coroutine function) or sync
        import inspect

        if inspect.iscoroutinefunction(func):
            # Async function - call directly with wait_for
            result = await asyncio.wait_for(func(*args, **kwargs), timeout=timeout)
        else:
            # Sync function - use run_in_executor
            loop = asyncio.get_running_loop()
            result = await asyncio.wait_for(
                loop.run_in_executor(_executor, functools.partial(func, *args, **kwargs)),
                timeout=timeout,
            )
        return result
    except asyncio.TimeoutError as e:
        if not wrap_errors:
            raise
        raise ToolError(
            tool_name="timeout_utils",
            message=f"Operation timed out after {timeout} seconds",
            error_type="TIMEOUT_ERROR",
            inputs={"timeout": timeout, "timeout_type": timeout_type},
        ) from e
    except Exception as e:
        if not wrap_errors:
            raise
        raise ToolError(
            tool_name="timeout_utils",
            message=f"Operation failed: {str(e)}",
            error_type="EXECUTION_ERROR",
            inputs={"timeout": timeout, "timeout_type": timeout_type},
        ) from e


def get_timeout(operation_type: str) -> float:
    """Get default timeout for operation type."""
    return DEFAULT_TIMEOUTS.get(operation_type, DEFAULT_TIMEOUTS["general"])

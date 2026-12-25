"""
Timeout utilities for threadpool operations.

This module provides centralized timeout handling for all async operations
that use threadpools, ensuring production resilience.
"""

import asyncio
from collections.abc import Callable
from concurrent.futures import Executor
import contextvars
import inspect
from typing import TypeVar

from agentflow_core.exceptions import ToolError

T = TypeVar("T")

# Default timeouts (in seconds)
DEFAULT_TIMEOUTS = {
    "file_operations": 30,
    "general": 60,
}


async def run_with_timeout(
    func: Callable[..., T],
    *args,
    timeout: float | None = None,  # noqa: ASYNC109  # ASYNC-1[owned-deadline]: the function enforces this deadline itself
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
            default executor. The secure-tool path passes its own dedicated, bounded executor so a
            sandbox storm can't starve the shared default pool — and the
            default pool can't starve sandboxed tools.
        *args, **kwargs: Arguments for func

    A sync ``func`` runs with the caller's contextvars (tenant, request, trace). A timeout abandons its thread: the
    caller gets the timeout, but the thread runs ``func`` to completion and keeps its pool slot until then, so a
    non-idempotent operation must settle its outcome itself (see ``S3Service._run_upload``).

    Returns:
        Result of func execution

    Raises:
        ToolError: If timeout occurs or execution fails
    """
    if timeout is None:
        timeout = DEFAULT_TIMEOUTS.get(timeout_type, DEFAULT_TIMEOUTS["general"])

    try:
        if inspect.iscoroutinefunction(func):
            # Async function - call directly with wait_for
            result = await asyncio.wait_for(func(*args, **kwargs), timeout=timeout)
        else:
            # Sync function - use run_in_executor
            loop = asyncio.get_running_loop()
            context = contextvars.copy_context()

            def call() -> T:
                return context.run(func, *args, **kwargs)

            result = await asyncio.wait_for(loop.run_in_executor(_executor, call), timeout=timeout)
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

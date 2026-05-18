"""
Framework-wide retry management for consistent retry behavior across components.
Centralizes retry configuration, execution, and error handling for tools and agents.

The RetryManager provides a unified approach to handling retries throughout the agent
framework, addressing several key challenges:

1. Configuration Consistency:
   - Standardizes retry parameters across all components
   - Provides sensible defaults while allowing component-specific overrides
   - Integrates with BaseTool retry configuration attributes

2. Execution Management:
   - Abstracts tenacity integration away from component code
   - Handles complex retry scenarios with different backoff strategies
   - Provides unified tracking of retry attempts

3. Error Handling:
   - Standardizes error reporting through ToolRetryFailedError
   - Preserves original error contexts and stack traces
   - Simplifies debugging of retry-related issues

4. Framework Integration:
   - Used by BaseAgent.call_tool for direct tool execution
   - Integrated with ToolExecutor for conversation-bound tool execution
   - Compatible with sub-agent execution patterns

Usage:
    # Configure retry settings
    retry_config = RetryManager.configure_retry(
        strategy=RetryStrategy.EXPONENTIAL_BACKOFF,
        max_retries=3
    )

    # Execute function with retry
    result = await RetryManager.execute_with_retry(
        my_async_function,
        retry_config,
        arg1, arg2, keyword=value
    )
"""

import asyncio
from collections.abc import Awaitable, Callable
from functools import wraps
import inspect
import logging
from typing import Any, TypeVar

import httpx

# Generic network and timeout exceptions (LiteLLM handles LLM-specific errors internally)
from tenacity import (
    RetryError,
    retry as tenacity_retry,
    retry_if_exception_type,
    stop_after_attempt,
    stop_after_delay,
    wait_fixed,
    wait_random_exponential,
)

from framework.exceptions import ToolNotFoundError, ToolRetryFailedError
from framework.models.core_models import RetryStrategy

logger = logging.getLogger(__name__)

# Type variable for generic return type
T = TypeVar("T")


class RetryManager:
    """
    Centralized manager for retry operations across the framework.
    Handles configuration, execution, and error reporting for retry operations.
    """

    @staticmethod
    def configure_retry(
        strategy: RetryStrategy = RetryStrategy.NONE,
        max_retries: int = 3,
        retry_delay: float = 0.5,
        backoff_factor: float = 2.0,
        retry_on_exceptions: list[type[Exception]] = None,
        max_retry_time: float | None = None,
        max_total_retry_time: float | None = None,
    ) -> dict[str, Any]:
        """
        Create a standardized retry configuration dictionary.

        Args:
            strategy: The retry strategy to use (none, fixed, exponential)
            max_retries: Maximum number of retry attempts
            retry_delay: Delay between retries in seconds
            backoff_factor: Multiplier for exponential backoff
            retry_on_exceptions: List of exception types to retry on
            max_retry_time: Per-wait cap (ceiling on any single backoff sleep)
            max_total_retry_time: Wall-clock ceiling on the *entire* retry
                sequence (sum of all attempts + backoffs). When set, the stop
                condition becomes ``stop_after_attempt | stop_after_delay`` so
                whichever bound trips first ends retrying. Used by the
                interactive LLM path to keep jittered retries inside the
                agent's total turn budget; ``None`` (default) preserves the
                attempt-only stop for tool/enrichment callers.

        Returns:
            Dictionary with retry configuration including tenacity decorator

        Raises:
            ValueError: If an invalid configuration is provided
        """
        retry_enabled = strategy != RetryStrategy.NONE

        # Validate configuration - if retry is enabled, max_retries cannot be None
        if retry_enabled and max_retries is None:
            raise ValueError("max_retries cannot be None when retry is enabled")

        max_attempts = max_retries + 1 if retry_enabled else 1

        # Default stop: cap attempt count. When a total-time budget is given,
        # OR it with stop_after_delay so the sequence also ends once the
        # wall-clock ceiling is hit (whichever trips first). This keeps the
        # interactive LLM path's jittered retries inside the agent turn
        # budget without changing the attempt-only stop for other callers.
        stop_condition = stop_after_attempt(max_attempts)
        if max_total_retry_time is not None:
            stop_condition = stop_condition | stop_after_delay(max_total_retry_time)

        retry_config = {
            "retry_enabled": retry_enabled,
            "max_attempts": max_attempts,
            "strategy": strategy,
            "retry_delay": retry_delay,
            "backoff_factor": backoff_factor,
            "max_retry_time": max_retry_time,
            "max_total_retry_time": max_total_retry_time,
            "stop": stop_condition,
        }

        # Configure retry conditions only if retries are enabled
        if retry_enabled:
            # Set up wait strategy based on configuration. The exponential
            # branch uses ``wait_random_exponential`` (jittered) rather than
            # bare ``wait_exponential`` so concurrent LLM calls that hit a
            # provider 429 simultaneously don't all back off in lockstep
            # and re-collide on the same retry tick — the classic
            # thundering-herd failure mode for shared rate limits.
            if strategy == RetryStrategy.EXPONENTIAL:
                retry_config["wait"] = wait_random_exponential(
                    multiplier=backoff_factor,
                    min=retry_delay,
                    max=max_retry_time or 60.0,
                )
            else:  # Fixed delay
                retry_config["wait"] = wait_fixed(retry_delay)

            # Set up exception types to retry on
            if retry_on_exceptions:
                retry_config["retry"] = retry_if_exception_type(tuple(retry_on_exceptions))
            else:
                # Default transient errors: network/timeout + LLM rate-limits
                # Import litellm error types lazily to avoid hard dep at module level
                _llm_retry_errors: tuple[type, ...] = ()
                try:
                    from litellm.exceptions import (
                        APIConnectionError as LiteLLMAPIConnectionError,
                        RateLimitError as LiteLLMRateLimitError,
                        ServiceUnavailableError as LiteLLMServiceUnavailableError,
                        Timeout as LiteLLMTimeout,
                    )

                    _llm_retry_errors = (
                        LiteLLMRateLimitError,
                        LiteLLMServiceUnavailableError,
                        LiteLLMAPIConnectionError,
                        LiteLLMTimeout,
                    )
                except ImportError:
                    pass
                default_retry_exceptions = (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.ConnectError,
                    asyncio.TimeoutError,
                    ConnectionError,
                    IOError,
                    *_llm_retry_errors,
                )
                retry_config["retry"] = retry_if_exception_type(default_retry_exceptions)
                retry_config["retry_on_exceptions"] = default_retry_exceptions

            # Create tenacity decorator
            retry_decorator = tenacity_retry(
                stop=retry_config["stop"],
                wait=retry_config["wait"],
                retry=retry_config["retry"],
                reraise=True,
            )
            retry_config["retry_decorator"] = retry_decorator
        else:
            retry_config["retry"] = None
            retry_config["retry_decorator"] = None

        return retry_config

    @staticmethod
    async def execute_with_retry(
        func: Callable[..., Awaitable[T]],
        retry_config: dict[str, Any],
        *args: Any,
        **kwargs: Any,
    ) -> T:
        """
        Execute an async function with configured retry logic.

        Args:
            func: The async function to execute with retry
            retry_config: Configuration dictionary from configure_retry
            *args: Positional arguments to pass to the function
            **kwargs: Keyword arguments to pass to the function

        Returns:
            The result of the function, preserving its original return type

        Raises:
            ToolRetryFailedError: If all retry attempts fail
            Exception: Any unhandled exception from the function
        """
        if not retry_config["retry_enabled"] or not retry_config["retry_decorator"]:
            # Execute without retry
            return await func(*args, **kwargs)

        # Execute with retry
        try:

            @retry_config["retry_decorator"]
            async def retry_wrapper():
                return await func(*args, **kwargs)

            return await retry_wrapper()

        except RetryError as e:
            # Extract information about the failed attempts
            last_exception = e.last_attempt.exception() if e.last_attempt else None
            attempts = e.last_attempt.attempt_number if e.last_attempt else 0

            # Create a dedicated ToolRetryFailedError
            retry_error = ToolRetryFailedError(
                message=f"Operation failed after {attempts} attempt(s)",
                attempts=attempts,
                last_exception=last_exception,
            )

            logger.error(
                f"Operation failed after {attempts} attempts. Last error: {last_exception}",
                exc_info=False,
            )

            raise retry_error from e


def retry(
    strategy: RetryStrategy = None,
    max_retries: int = None,
    retry_delay: float = None,
    backoff_factor: float = None,
    retry_on_exceptions: list[type[Exception]] | None = None,
    max_retry_time: float | None = None,
):
    """
    Universal retry decorator that auto-detects tool vs explicit configuration.

    Auto-detects tool configuration if:
    - Function has parameters named 'tool_name' and the first parameter suggests it's a method
    - No explicit retry parameters are provided to the decorator

    Args:
        strategy: The retry strategy to use (explicit mode)
        max_retries: Maximum number of retry attempts (explicit mode)
        retry_delay: Delay between retries in seconds (explicit mode)
        backoff_factor: Multiplier for exponential backoff (explicit mode)
        retry_on_exceptions: List of exception types to retry on (explicit mode)
        max_retry_time: Maximum time to spend on retries (explicit mode)

    Returns:
        Decorator function
    """

    def decorator(func: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        # Auto-detect if this should use tool configuration
        sig = inspect.signature(func)
        param_names = list(sig.parameters.keys())

        # Check if this looks like a tool call method:
        # - Has 'tool_name' parameter
        # - First parameter suggests it's a method (typically 'self')
        # - No explicit retry parameters provided to decorator
        use_tool_config = (
            len(param_names) >= 2
            and "tool_name" in param_names
            and param_names[0] in ("self", "cls")
            and all(
                param is None
                for param in [
                    strategy,
                    max_retries,
                    retry_delay,
                    backoff_factor,
                    retry_on_exceptions,
                    max_retry_time,
                ]
            )
        )

        @wraps(func)
        async def wrapper(*args, **kwargs):
            if use_tool_config:
                # Extract retry configuration from tool instance
                self = args[0]

                # Try to get tool_name from args[1] first (positional), then from kwargs
                tool_name = None
                if len(args) > 1:
                    tool_name = args[1]
                elif "tool_name" in kwargs:
                    tool_name = kwargs["tool_name"]
                else:
                    raise ValueError("tool_name not found in function arguments")

                # Try to get tool_instance from args[2] first (positional), then from kwargs
                tool_instance = None
                if len(args) > 2:
                    tool_instance = args[2]
                elif "tool_instance" in kwargs:
                    tool_instance = kwargs["tool_instance"]
                else:
                    # Fallback: get tool instance from tool manager
                    tool_instance = self.tool_manager.get_tool(tool_name)
                    if not tool_instance:
                        raise ToolNotFoundError(
                            message=f"Tool '{tool_name}' is not registered with agent '{self.name}'.",
                            tool_name=tool_name,
                        )

                # Extract retry configuration from tool instance
                retry_params = {
                    "strategy": tool_instance.retry_strategy or RetryStrategy.NONE,
                    "max_retries": tool_instance.max_retries or 0,
                    "retry_delay": tool_instance.retry_delay or 1.0,
                    "backoff_factor": tool_instance.backoff_factor or 2.0,
                    "retry_on_exceptions": tool_instance.retry_on_exceptions,
                    "max_retry_time": tool_instance.max_retry_time,
                }

                # Filter out None values
                active_retry_params = {k: v for k, v in retry_params.items() if v is not None}

                # Configure retry using RetryManager
                retry_config = RetryManager.configure_retry(**active_retry_params)

                # Create wrapper function for RetryManager.execute_with_retry
                async def execute_function():
                    return await func(*args, **kwargs)

            else:
                # Use provided parameters
                retry_params = {}
                if strategy is not None:
                    retry_params["strategy"] = strategy
                if max_retries is not None:
                    retry_params["max_retries"] = max_retries
                if retry_delay is not None:
                    retry_params["retry_delay"] = retry_delay
                if backoff_factor is not None:
                    retry_params["backoff_factor"] = backoff_factor
                if retry_on_exceptions is not None:
                    retry_params["retry_on_exceptions"] = retry_on_exceptions
                if max_retry_time is not None:
                    retry_params["max_retry_time"] = max_retry_time

                # Set defaults if nothing provided
                if not retry_params:
                    retry_params = {
                        "strategy": RetryStrategy.EXPONENTIAL,
                        "max_retries": 3,
                        "retry_delay": 0.5,
                        "backoff_factor": 2.0,
                    }

                retry_config = RetryManager.configure_retry(**retry_params)

                async def execute_function():
                    return await func(*args, **kwargs)

            # Execute with retry
            return await RetryManager.execute_with_retry(execute_function, retry_config)

        return wrapper

    return decorator

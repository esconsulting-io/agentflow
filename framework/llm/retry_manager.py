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
import logging
from typing import Any, TypeVar

import httpx

# Generic network and timeout exceptions (LiteLLM handles LLM-specific errors internally)
from tenacity import (
    RetryError,
    retry as tenacity_retry,
    retry_if_exception,
    stop_after_attempt,
    stop_after_delay,
    wait_fixed,
    wait_random_exponential,
)

from framework.exceptions import ToolError, ToolRetryFailedError
from framework.models.core_models import RetryStrategy

logger = logging.getLogger(__name__)

# Type variable for generic return type
T = TypeVar("T")


def _retry_if_retryable_exception_type(exception_types: tuple[type[Exception], ...]):
    def _is_retryable_exception(exc: BaseException) -> bool:
        if not isinstance(exc, exception_types):
            return False
        return not (isinstance(exc, ToolError) and not exc.is_retryable)

    return retry_if_exception(_is_retryable_exception)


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
                retry_config["retry"] = _retry_if_retryable_exception_type(tuple(retry_on_exceptions))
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
                retry_config["retry"] = _retry_if_retryable_exception_type(default_retry_exceptions)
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

"""
Framework-wide retry management for consistent retry behavior across components.

``RetryManager`` centralizes tenacity configuration, execution, and retryable
error checks for callers that own their retry boundary. Current integration
points include ``Tool.run`` per-tool retry config, MCP runtime tool calls, and
knowledge enrichment processing. ``provider_retry_after_seconds`` reads the wait a
provider asked for; the interactive LLM stream-open retry in ``LiteLLMService``
and the chat error classifier use it. Conversation tool orchestration delegates retries to the tool being
run rather than retrying in ``ToolExecutor``.

Usage:
    retry_config = RetryManager.configure_retry(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=3,
    )

    result = await RetryManager.execute_with_retry(
        my_async_function,
        retry_config,
        arg1,
        arg2,
        keyword=value,
    )
"""

import asyncio
from collections.abc import Awaitable, Callable
from enum import Enum
import math
from typing import Any, TypeVar

import httpx

# Generic network and timeout exceptions (LiteLLM handles LLM-specific errors internally)
from tenacity import (
    retry as tenacity_retry,
    retry_if_exception,
    stop_after_attempt,
    stop_before_delay,
    wait_fixed,
    wait_random_exponential,
)

from agentflow_core.exceptions import ToolError
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.http_headers import parse_retry_after

# Type variable for generic return type
T = TypeVar("T")


def log_provider_retry_exhausted(
    exc: BaseException, *, owner: str, attempts: int, elapsed_seconds: float, stop_reason: str
) -> None:
    get_logger().warning(
        f"Provider stream retry limit reached after {attempts} attempt(s) with {type(exc).__name__}",
        event="llm.stream_open_retry_exhausted",
        data={
            "owner": owner,
            "error_type": type(exc).__name__,
            "status_code": getattr(exc, "status_code", None),
            "provider": getattr(exc, "llm_provider", None),
            "model": getattr(exc, "model", None),
            "attempts": attempts,
            "elapsed_ms": int(elapsed_seconds * 1000),
            "retry_after_seconds": provider_retry_after_seconds(exc),
            "stop_reason": stop_reason,
        },
    )


def provider_retry_after_seconds(exc: BaseException) -> float | None:
    """Read a native cooldown or both LiteLLM provider header sources, without losing the requested wait."""
    value = getattr(exc, "retry_after", None)
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
        return float(value)
    headers = httpx.Headers()
    for source in (
        getattr(getattr(exc, "response", None), "headers", None),
        getattr(exc, "litellm_response_headers", None),
    ):
        if source:
            headers.update(httpx.Headers(source))
    retry_after_ms = headers.get("retry-after-ms")
    if retry_after_ms is not None:
        try:
            milliseconds = float(retry_after_ms)
        except ValueError:
            pass
        else:
            if math.isfinite(milliseconds):
                return max(0.0, milliseconds / 1000)
    return parse_retry_after(headers.get("retry-after"))


def _retry_if_retryable_exception_type(exception_types: tuple[type[Exception], ...]):
    def _is_retryable_exception(exc: BaseException) -> bool:
        if not isinstance(exc, exception_types):
            return False
        return not (isinstance(exc, ToolError) and not exc.is_retryable)

    return retry_if_exception(_is_retryable_exception)


class RetryStrategy(str, Enum):
    """Retry strategy for tool execution."""

    NONE = "none"  # No retries
    FIXED = "fixed"  # Retry with a fixed delay
    EXPONENTIAL = "exponential"  # Retry with exponential backoff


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
        retry_on_exceptions: list[type[Exception]] | None = None,
        max_retry_time: float | None = None,
        max_total_retry_time: float | None = None,
        respect_retry_after: bool = False,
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
                condition becomes ``stop_after_attempt | stop_before_delay`` so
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
        # OR it with stop_before_delay so the sequence also ends once the
        # wall-clock ceiling is hit (whichever trips first). This keeps the
        # interactive LLM path's jittered retries inside the agent turn
        # budget without changing the attempt-only stop for other callers.
        stop_condition = stop_after_attempt(max_attempts)
        if max_total_retry_time is not None:
            stop_condition = stop_condition | stop_before_delay(max_total_retry_time)

        retry_config = {
            "retry_enabled": retry_enabled,
            "max_attempts": max_attempts,
            "strategy": strategy,
            "retry_delay": retry_delay,
            "backoff_factor": backoff_factor,
            "max_retry_time": max_retry_time,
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

            if respect_retry_after:
                jittered_wait = retry_config["wait"]

                def provider_wait(state):
                    cooldown = provider_retry_after_seconds(state.outcome.exception())
                    return cooldown if cooldown is not None else jittered_wait(state)

                retry_config["wait"] = provider_wait

            # Set up exception types to retry on
            if retry_on_exceptions:
                retry_config["retry"] = _retry_if_retryable_exception_type(tuple(retry_on_exceptions))
            else:
                from litellm.exceptions import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only for SDK requests or errors
                    APIConnectionError as LiteLLMAPIConnectionError,
                    RateLimitError as LiteLLMRateLimitError,
                    ServiceUnavailableError as LiteLLMServiceUnavailableError,
                    Timeout as LiteLLMTimeout,
                )

                # Default transient errors: network/timeout + LLM rate-limits
                default_retry_exceptions = (
                    ToolError,
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.ConnectError,
                    asyncio.TimeoutError,
                    ConnectionError,
                    IOError,
                    LiteLLMRateLimitError,
                    LiteLLMServiceUnavailableError,
                    LiteLLMAPIConnectionError,
                    LiteLLMTimeout,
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
            Exception: The final exception raised by the function after retries
                are exhausted. ``configure_retry`` uses ``reraise=True`` so
                tenacity preserves the original exception type instead of
                wrapping it in ``RetryError``.
        """
        if not retry_config["retry_enabled"] or not retry_config["retry_decorator"]:
            # Execute without retry
            return await func(*args, **kwargs)

        @retry_config["retry_decorator"]
        async def retry_wrapper():
            return await func(*args, **kwargs)

        return await retry_wrapper()

"""Retry behavior: jitter varies within its bounds, fixed delays stay fixed,
non-retryable tool failures stop immediately, and exhausted retries preserve
the original exception.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tenacity import wait_fixed

from framework.exceptions import ToolExecutionError
from framework.llm.retry_manager import RetryManager
from framework.models.enums import RetryStrategy


def _retry_state(attempt_number: int) -> SimpleNamespace:
    """Build a minimal ``RetryCallState`` stand-in.

    Tenacity's ``wait_*`` callables only read ``attempt_number`` and
    (sometimes) ``outcome``; a SimpleNamespace satisfies the duck-typed
    interface without pulling in the real tenacity machinery.
    """
    return SimpleNamespace(attempt_number=attempt_number, outcome=None)


def test_jittered_wait_varies_across_calls():
    """Two evaluations at the same attempt number must produce
    different waits. Bare ``wait_exponential`` is deterministic; the
    jittered variant samples from ``random.uniform(0, exp_cap)``, so
    two consecutive evaluations should virtually never collide."""
    config = RetryManager.configure_retry(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=5,
        retry_delay=0.5,
        backoff_factor=2.0,
        max_retry_time=60.0,
    )
    wait_fn = config["wait"]

    samples = {wait_fn(_retry_state(3)) for _ in range(20)}
    # 20 draws from a continuous distribution colliding to a single value
    # would require ~0% probability — so >1 unique sample is the proof.
    assert len(samples) > 1


def test_jittered_wait_respects_min_and_max():
    """Jittered wait must stay within the configured ``[min, max]`` band
    across the full attempt range. Without this bound the exponential
    cap would be free to overshoot ``max_retry_time`` and stall the
    caller past its deadline."""
    retry_delay = 0.5
    max_retry_time = 60.0
    config = RetryManager.configure_retry(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=10,
        retry_delay=retry_delay,
        backoff_factor=2.0,
        max_retry_time=max_retry_time,
    )
    wait_fn = config["wait"]

    for attempt in range(1, 11):
        for _ in range(10):
            value = wait_fn(_retry_state(attempt))
            assert retry_delay <= value <= max_retry_time, (
                f"attempt={attempt} produced wait={value} outside [{retry_delay}, {max_retry_time}]"
            )


def test_fixed_strategy_unchanged():
    """The ``FIXED`` branch must still resolve to ``wait_fixed`` —
    only the exponential branch was swapped to jitter."""
    config = RetryManager.configure_retry(
        strategy=RetryStrategy.FIXED,
        max_retries=2,
        retry_delay=0.25,
    )

    assert isinstance(config["wait"], wait_fixed)


async def test_tool_error_marked_not_retryable_bypasses_matching_retry_type():
    attempts = 0
    config = RetryManager.configure_retry(
        strategy=RetryStrategy.FIXED,
        max_retries=3,
        retry_delay=0,
        retry_on_exceptions=[ToolExecutionError],
    )

    async def fail_with_non_retryable_tool_error():
        nonlocal attempts
        attempts += 1
        raise ToolExecutionError(
            "approval denied",
            tool_name="approval_tool",
            is_retryable=False,
            error_type="APPROVAL_DENIED",
        )

    with pytest.raises(ToolExecutionError, match="approval denied"):
        await RetryManager.execute_with_retry(fail_with_non_retryable_tool_error, config)

    assert attempts == 1


async def test_default_retry_catches_retryable_tool_execution_error():
    attempts = 0
    config = RetryManager.configure_retry(
        strategy=RetryStrategy.FIXED,
        max_retries=1,
        retry_delay=0,
    )

    async def fail_once_with_retryable_tool_error():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ToolExecutionError(
                "temporary tool execution failure",
                tool_name="retryable_tool",
                is_retryable=True,
            )
        return "ok"

    result = await RetryManager.execute_with_retry(fail_once_with_retryable_tool_error, config)

    assert result == "ok"
    assert attempts == 2


async def test_exhausted_retry_raises_original_exception():
    config = RetryManager.configure_retry(
        strategy=RetryStrategy.FIXED,
        max_retries=1,
        retry_delay=0,
        retry_on_exceptions=[ConnectionError],
    )
    attempts = 0

    async def fail_with_connection_error():
        nonlocal attempts
        attempts += 1
        raise ConnectionError("temporary network failure")

    with pytest.raises(ConnectionError, match="temporary network failure"):
        await RetryManager.execute_with_retry(fail_with_connection_error, config)

    assert attempts == 2


def test_retry_after_on_litellm_headers_is_read_when_response_headers_lack_it():
    """A Responses API 429 whose ``response`` carries unrelated headers still
    yields the wait litellm recorded on ``litellm_response_headers``."""
    import httpx
    from litellm.exceptions import RateLimitError

    from framework.llm.retry_manager import provider_retry_after_seconds

    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    exc = RateLimitError(
        message="rate limited",
        llm_provider="openai",
        model="gpt-6-luna",
        response=httpx.Response(429, headers={"content-type": "application/json"}, request=request),
    )
    exc.litellm_response_headers = {"retry-after": "7"}

    assert provider_retry_after_seconds(exc) == 7.0


async def test_provider_cooldown_stops_before_total_retry_deadline():
    from framework.llm.providers.errors import ProviderRateLimitError

    attempts = 0
    config = RetryManager.configure_retry(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=2,
        max_total_retry_time=0.01,
        retry_on_exceptions=[ProviderRateLimitError],
        respect_retry_after=True,
    )

    async def rejected():
        nonlocal attempts
        attempts += 1
        raise ProviderRateLimitError("cooldown", retry_after=60)

    with pytest.raises(ProviderRateLimitError):
        await RetryManager.execute_with_retry(rejected, config)
    assert attempts == 1

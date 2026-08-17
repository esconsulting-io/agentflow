"""Unit tests for the exponential backoff jitter swap in ``RetryManager``.

The exponential branch of ``RetryManager.configure_retry`` now uses
``tenacity.wait_random_exponential`` instead of bare ``wait_exponential``.
This test pins:

- the configured wait strategy is the jittered variant (regression: keep
  it from silently sliding back to the deterministic primitive);
- two calls at the same attempt number produce different waits (proves
  jitter actually fires); and
- jittered waits stay within the ``[retry_delay, max_retry_time]`` band
  the caller configured.

Together these guarantee that concurrent LLM rate-limit retries don't
all fire in lockstep and re-collide on the same provider 429 — the
thundering-herd failure mode the swap is meant to prevent.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from tenacity import wait_fixed, wait_random_exponential

from framework.exceptions import ToolExecutionError
from framework.llm.retry_manager import RetryManager
from framework.models.core_models import RetryStrategy

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _retry_state(attempt_number: int) -> SimpleNamespace:
    """Build a minimal ``RetryCallState`` stand-in.

    Tenacity's ``wait_*`` callables only read ``attempt_number`` and
    (sometimes) ``outcome``; a SimpleNamespace satisfies the duck-typed
    interface without pulling in the real tenacity machinery.
    """
    return SimpleNamespace(attempt_number=attempt_number, outcome=None)


def test_exponential_strategy_uses_jittered_wait():
    """``RetryStrategy.EXPONENTIAL`` must produce ``wait_random_exponential``,
    not ``wait_exponential``. Pinning this prevents an accidental revert
    that would silently remove jitter from every retrying LLM call."""
    config = RetryManager.configure_retry(
        strategy=RetryStrategy.EXPONENTIAL,
        max_retries=3,
        retry_delay=0.5,
        backoff_factor=2.0,
        max_retry_time=60.0,
    )

    assert isinstance(config["wait"], wait_random_exponential)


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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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

"""
Hierarchical timeout management for knowledge framework operations.

This module provides structured timeout configuration and management to prevent
hanging requests and resource exhaustion across all async operations.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class TimeoutCategory(Enum):
    """Categories of operations with different timeout characteristics."""

    EMBEDDING = "embedding"  # AI model inference
    SEARCH = "search"  # Vector database queries
    NETWORK = "network"  # External API calls
    PROCESSING = "processing"  # Document processing
    INDEXING = "indexing"  # Vector database indexing
    CONTEXTUAL = "contextual"  # Contextual retrieval


@dataclass
class TimeoutConfig:
    """Hierarchical timeout configuration."""

    # Base timeout values (seconds)
    embedding_timeout: float = 30.0
    search_timeout: float = 20.0
    network_timeout: float = 15.0
    processing_timeout: float = 60.0
    indexing_timeout: float = 300.0  # 5 minutes for indexing
    contextual_timeout: float = 45.0

    # Scaling factors for different scenarios
    batch_multiplier: float = 1.5  # Multiplier for batch operations
    retry_multiplier: float = 1.2  # Additional time for retries
    large_doc_multiplier: float = 2.0  # Multiplier for large documents

    # Circuit breaker settings
    max_consecutive_failures: int = 5
    circuit_open_timeout: float = 60.0  # 1 minute

    # Hierarchical overrides
    category_overrides: dict[TimeoutCategory, float] = field(default_factory=dict)
    operation_overrides: dict[str, float] = field(default_factory=dict)

    def get_timeout(
        self,
        category: TimeoutCategory,
        operation: str | None = None,
        batch_size: int | None = None,
        is_retry: bool = False,
        is_large_doc: bool = False,
    ) -> float:
        """Get the appropriate timeout for a specific operation."""
        # Start with base timeout for category
        timeout = self.category_overrides.get(
            category, getattr(self, f"{category.value}_timeout")
        )

        # Apply operation-specific override
        if operation:
            timeout = self.operation_overrides.get(operation, timeout)

        # Apply multipliers
        if batch_size and batch_size > 10:
            timeout *= min(self.batch_multiplier, 1 + (batch_size / 100))

        if is_retry:
            timeout *= self.retry_multiplier

        if is_large_doc:
            timeout *= self.large_doc_multiplier

        return timeout


class CircuitBreakerState(Enum):
    """Circuit breaker states."""

    CLOSED = "closed"  # Normal operation
    OPEN = "open"  # Failing, requests rejected
    HALF_OPEN = "half_open"  # Testing if service recovered


@dataclass
class CircuitBreaker:
    """Circuit breaker for preventing cascading failures."""

    name: str
    failure_threshold: int = 5
    recovery_timeout: float = 60.0
    success_threshold: int = 2

    # Internal state
    state: CircuitBreakerState = CircuitBreakerState.CLOSED
    failure_count: int = 0
    success_count: int = 0
    last_failure_time: float | None = None

    async def call(self, func: Callable[..., T], *args, **kwargs) -> T | None:
        """Execute function with circuit breaker protection."""
        if self.state == CircuitBreakerState.OPEN:
            if time.time() - (self.last_failure_time or 0) > self.recovery_timeout:
                self.state = CircuitBreakerState.HALF_OPEN
                self.success_count = 0
            else:
                logger.warning(
                    f"Circuit breaker {self.name} is OPEN, rejecting request"
                )
                return None

        try:
            result = await func(*args, **kwargs)

            if self.state == CircuitBreakerState.HALF_OPEN:
                self.success_count += 1
                if self.success_count >= self.success_threshold:
                    self.state = CircuitBreakerState.CLOSED
                    self.failure_count = 0
                    logger.info(f"Circuit breaker {self.name} recovered to CLOSED")
            else:
                # Reset failure count on success
                self.failure_count = 0

            return result

        except Exception as e:
            self.failure_count += 1
            self.last_failure_time = time.time()

            if self.failure_count >= self.failure_threshold:
                self.state = CircuitBreakerState.OPEN
                logger.warning(
                    f"Circuit breaker {self.name} opened due to {self.failure_count} failures"
                )

            raise e


class TimeoutManager:
    """Central timeout management with circuit breakers."""

    def __init__(self, config: TimeoutConfig | None = None):
        self.config = config or TimeoutConfig()
        self.circuit_breakers: dict[str, CircuitBreaker] = {}
        self.operation_metrics: dict[str, dict[str, Any]] = {}

    def get_circuit_breaker(self, name: str) -> CircuitBreaker:
        """Get or create a circuit breaker for an operation."""
        if name not in self.circuit_breakers:
            self.circuit_breakers[name] = CircuitBreaker(
                name=name,
                failure_threshold=self.config.max_consecutive_failures,
                recovery_timeout=self.config.circuit_open_timeout,
            )
        return self.circuit_breakers[name]

    async def execute_with_timeout(
        self,
        func: Callable[..., T],
        category: TimeoutCategory,
        operation: str | None = None,
        batch_size: int | None = None,
        is_retry: bool = False,
        is_large_doc: bool = False,
        use_circuit_breaker: bool = True,
        *args,
        **kwargs,
    ) -> T:
        """Execute a function with appropriate timeout and circuit breaker protection."""
        timeout = self.config.get_timeout(
            category, operation, batch_size, is_retry, is_large_doc
        )

        # Get circuit breaker if enabled
        circuit_breaker = None
        if use_circuit_breaker and operation:
            circuit_breaker = self.get_circuit_breaker(operation)

        start_time = time.time()

        try:
            if circuit_breaker:
                result = await circuit_breaker.call(
                    self._execute_with_timeout_wrapper, func, timeout, *args, **kwargs
                )
            else:
                result = await self._execute_with_timeout_wrapper(
                    func, timeout, *args, **kwargs
                )

            # Record success metrics
            execution_time = time.time() - start_time
            self._record_success(operation, execution_time, timeout)

            return result

        except asyncio.TimeoutError:
            execution_time = time.time() - start_time
            self._record_timeout(operation, execution_time, timeout)
            logger.warning(
                f"Operation {operation} timed out after {execution_time:.2f}s (limit: {timeout}s)"
            )
            raise

        except Exception as e:
            execution_time = time.time() - start_time
            self._record_failure(operation, execution_time, str(e))
            raise

    async def _execute_with_timeout_wrapper(
        self, func: Callable[..., T], timeout: float, *args, **kwargs
    ) -> T:
        """Wrapper to execute function with timeout."""
        return await asyncio.wait_for(func(*args, **kwargs), timeout=timeout)

    def _record_success(
        self, operation: str | None, execution_time: float, timeout: float
    ):
        """Record successful operation metrics."""
        if operation:
            if operation not in self.operation_metrics:
                self.operation_metrics[operation] = {
                    "success_count": 0,
                    "timeout_count": 0,
                    "failure_count": 0,
                    "total_time": 0.0,
                    "max_time": 0.0,
                    "avg_time": 0.0,
                }

            metrics = self.operation_metrics[operation]
            metrics["success_count"] += 1
            metrics["total_time"] += execution_time
            metrics["max_time"] = max(metrics["max_time"], execution_time)
            metrics["avg_time"] = metrics["total_time"] / metrics["success_count"]

    def _record_timeout(
        self, operation: str | None, execution_time: float, timeout: float
    ):
        """Record timeout metrics."""
        if operation:
            if operation not in self.operation_metrics:
                self.operation_metrics[operation] = {
                    "success_count": 0,
                    "timeout_count": 0,
                    "failure_count": 0,
                    "total_time": 0.0,
                    "max_time": 0.0,
                    "avg_time": 0.0,
                }

            metrics = self.operation_metrics[operation]
            metrics["timeout_count"] += 1

    def _record_failure(self, operation: str | None, execution_time: float, error: str):
        """Record failure metrics."""
        if operation:
            if operation not in self.operation_metrics:
                self.operation_metrics[operation] = {
                    "success_count": 0,
                    "timeout_count": 0,
                    "failure_count": 0,
                    "total_time": 0.0,
                    "max_time": 0.0,
                    "avg_time": 0.0,
                }

            metrics = self.operation_metrics[operation]
            metrics["failure_count"] += 1

    def get_metrics(self) -> dict[str, Any]:
        """Get timeout and circuit breaker metrics."""
        return {
            "operation_metrics": self.operation_metrics,
            "circuit_breakers": {
                name: {
                    "state": cb.state.value,
                    "failure_count": cb.failure_count,
                    "success_count": cb.success_count,
                    "last_failure_time": cb.last_failure_time,
                }
                for name, cb in self.circuit_breakers.items()
            },
        }


# Global timeout manager instance
timeout_manager = TimeoutManager()


@asynccontextmanager
async def timeout_context(
    category: TimeoutCategory, operation: str | None = None, **kwargs
):
    """
    Context manager for timeout-protected operations.

    Usage:
        async with timeout_context(TimeoutCategory.SEARCH, "vector_search"):
            results = await vector_db.search(query, **kwargs)
    """
    # This is a simplified version - in practice you'd integrate with the timeout manager
    timeout = timeout_manager.config.get_timeout(category, operation, **kwargs)

    try:
        yield timeout
    except asyncio.TimeoutError:
        logger.error(f"Operation {operation} timed out after {timeout}s")
        raise
    finally:
        # Could add cleanup logic here
        pass


# Convenience functions for common timeout patterns
async def with_embedding_timeout(
    func: Callable[..., T], operation: str = "embedding", **kwargs
) -> T:
    """Execute embedding operation with appropriate timeout."""
    return await timeout_manager.execute_with_timeout(
        func, TimeoutCategory.EMBEDDING, operation, **kwargs
    )


async def with_search_timeout(
    func: Callable[..., T], operation: str = "search", **kwargs
) -> T:
    """Execute search operation with appropriate timeout."""
    return await timeout_manager.execute_with_timeout(
        func, TimeoutCategory.SEARCH, operation, **kwargs
    )


async def with_network_timeout(
    func: Callable[..., T], operation: str = "network", **kwargs
) -> T:
    """Execute network operation with appropriate timeout."""
    return await timeout_manager.execute_with_timeout(
        func, TimeoutCategory.NETWORK, operation, **kwargs
    )


async def with_processing_timeout(
    func: Callable[..., T], operation: str = "processing", **kwargs
) -> T:
    """Execute processing operation with appropriate timeout."""
    return await timeout_manager.execute_with_timeout(
        func, TimeoutCategory.PROCESSING, operation, **kwargs
    )

"""
Circuit breaker patterns for handling service failures.

This module provides circuit breaker functionality to prevent cascading failures
by temporarily stopping requests to failing services.
"""

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Generic, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


class CircuitBreakerState(Enum):
    """Circuit breaker states."""

    CLOSED = "closed"  # Normal operation
    OPEN = "open"  # Failing, requests blocked
    HALF_OPEN = "half_open"  # Testing recovery


@dataclass
class CircuitBreakerConfig:
    """Configuration for circuit breaker."""

    failure_threshold: int = 5
    recovery_timeout: float = 60.0
    success_threshold: int = 3
    name: str | None = None


class CircuitBreakerError(Exception):
    """Raised when circuit breaker is open."""

    pass


class CircuitBreaker(Generic[T]):
    """Circuit breaker for handling service failures."""

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: float = 60.0,
        success_threshold: int = 3,
        name: str | None = None,
    ):
        """
        Initialize circuit breaker.

        Args:
            failure_threshold: Number of failures before opening circuit
            recovery_timeout: Seconds to wait before attempting recovery
            success_threshold: Number of successes needed to close circuit
            name: Optional name for logging
        """
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.success_threshold = success_threshold
        self.name = name or "CircuitBreaker"

        # State tracking
        self.state = CircuitBreakerState.CLOSED
        self.failure_count = 0
        self.success_count = 0
        self.last_failure_time: float | None = None
        self.last_success_time: float | None = None

        # Statistics
        self.total_requests = 0
        self.total_failures = 0
        self.total_successes = 0
        self.times_opened = 0
        self.times_closed = 0

        self._lock = asyncio.Lock()

        logger.info(
            f"{self.name} initialized: failure_threshold={failure_threshold}, recovery_timeout={recovery_timeout}s"
        )

    async def call(self, func: Callable[..., T], *args, **kwargs) -> T:
        """
        Execute function with circuit breaker protection.

        Args:
            func: Function to execute
            *args: Positional arguments
            **kwargs: Keyword arguments

        Returns:
            Result of function execution

        Raises:
            CircuitBreakerError: If circuit is open
        """
        async with self._lock:
            self.total_requests += 1

            # Check if we should transition to HALF_OPEN
            if self._should_attempt_reset():
                self._attempt_reset()

            # Reject if circuit is OPEN
            if self.state == CircuitBreakerState.OPEN:
                raise CircuitBreakerError(
                    f"Circuit breaker '{self.name}' is OPEN - service unavailable"
                )

        # Execute function
        try:
            if asyncio.iscoroutinefunction(func):
                result = await func(*args, **kwargs)
            else:
                result = func(*args, **kwargs)

            await self._on_success()
            return result

        except Exception as e:
            await self._on_failure(e)
            raise

    def _should_attempt_reset(self) -> bool:
        """Check if we should attempt to reset the circuit."""
        return (
            self.state == CircuitBreakerState.OPEN
            and self.last_failure_time is not None
            and (time.time() - self.last_failure_time) > self.recovery_timeout
        )

    def _attempt_reset(self):
        """Attempt to reset circuit to HALF_OPEN."""
        self.state = CircuitBreakerState.HALF_OPEN
        self.success_count = 0
        logger.info(f"{self.name} attempting reset to HALF_OPEN")

    async def _on_success(self):
        """Handle successful execution."""
        async with self._lock:
            self.total_successes += 1
            self.failure_count = 0
            self.last_success_time = time.time()

            if self.state == CircuitBreakerState.HALF_OPEN:
                self.success_count += 1
                logger.debug(
                    f"{self.name} success in HALF_OPEN state ({self.success_count}/{self.success_threshold})"
                )

                if self.success_count >= self.success_threshold:
                    self.state = CircuitBreakerState.CLOSED
                    self.success_count = 0
                    self.times_closed += 1
                    logger.info(
                        f"{self.name} circuit CLOSED after {self.success_threshold} successes"
                    )

            elif self.state == CircuitBreakerState.CLOSED:
                logger.debug(f"{self.name} success in CLOSED state")

    async def _on_failure(self, exception: Exception):
        """Handle failed execution."""
        async with self._lock:
            self.total_failures += 1
            self.failure_count += 1
            self.last_failure_time = time.time()

            logger.debug(
                f"{self.name} failure ({self.failure_count}/{self.failure_threshold}): {exception}"
            )

            if self.state == CircuitBreakerState.CLOSED:
                if self.failure_count >= self.failure_threshold:
                    self.state = CircuitBreakerState.OPEN
                    self.times_opened += 1
                    logger.warning(
                        f"{self.name} circuit OPENED after {self.failure_threshold} failures"
                    )

            elif self.state == CircuitBreakerState.HALF_OPEN:
                self.state = CircuitBreakerState.OPEN
                self.success_count = 0
                self.times_opened += 1
                logger.warning(
                    f"{self.name} circuit OPENED from HALF_OPEN after failure"
                )

    async def get_stats(self) -> dict[str, Any]:
        """Get circuit breaker statistics."""
        async with self._lock:
            return {
                "name": self.name,
                "state": self.state.value,
                "failure_threshold": self.failure_threshold,
                "recovery_timeout": self.recovery_timeout,
                "success_threshold": self.success_threshold,
                "failure_count": self.failure_count,
                "success_count": self.success_count,
                "total_requests": self.total_requests,
                "total_failures": self.total_failures,
                "total_successes": self.total_successes,
                "times_opened": self.times_opened,
                "times_closed": self.times_closed,
                "last_failure_time": self.last_failure_time,
                "last_success_time": self.last_success_time,
                "failure_rate": (
                    (self.total_failures / self.total_requests * 100)
                    if self.total_requests > 0
                    else 0.0
                ),
                "time_since_last_failure": (
                    time.time() - self.last_failure_time
                    if self.last_failure_time
                    else None
                ),
            }

    async def reset_stats(self):
        """Reset statistics (but not state)."""
        async with self._lock:
            self.total_requests = 0
            self.total_failures = 0
            self.total_successes = 0
            self.times_opened = 0
            self.times_closed = 0
            logger.info(f"{self.name} statistics reset")

    async def force_open(self):
        """Force circuit breaker to OPEN state."""
        async with self._lock:
            self.state = CircuitBreakerState.OPEN
            self.last_failure_time = time.time()
            self.times_opened += 1
            logger.warning(f"{self.name} circuit FORCED OPEN")

    async def force_close(self):
        """Force circuit breaker to CLOSED state."""
        async with self._lock:
            self.state = CircuitBreakerState.CLOSED
            self.failure_count = 0
            self.success_count = 0
            self.times_closed += 1
            logger.info(f"{self.name} circuit FORCED CLOSED")

    def __repr__(self) -> str:
        return f"CircuitBreaker(name='{self.name}', state={self.state.value}, failures={self.failure_count}/{self.failure_threshold})"


class GlobalCircuitBreakerManager:
    """Global circuit breaker manager for system-wide circuit breaking."""

    def __init__(self):
        self._breakers: dict[str, CircuitBreaker] = {}
        self._lock = asyncio.Lock()

    async def get_breaker(
        self,
        name: str,
        failure_threshold: int = 5,
        recovery_timeout: float = 60.0,
        success_threshold: int = 3,
    ) -> CircuitBreaker:
        """Get or create a circuit breaker by name."""
        async with self._lock:
            if name not in self._breakers:
                self._breakers[name] = CircuitBreaker(
                    failure_threshold=failure_threshold,
                    recovery_timeout=recovery_timeout,
                    success_threshold=success_threshold,
                    name=name,
                )
                logger.info(f"Created global circuit breaker: {name}")

            return self._breakers[name]

    async def call(self, name: str, func: Callable[..., T], *args, **kwargs) -> T:
        """Execute function with named circuit breaker."""
        if name not in self._breakers:
            raise ValueError(f"Circuit breaker '{name}' not found")

        return await self._breakers[name].call(func, *args, **kwargs)

    async def get_all_stats(self) -> dict[str, dict[str, Any]]:
        """Get statistics for all circuit breakers."""
        async with self._lock:
            stats = {}
            for name, breaker in self._breakers.items():
                stats[name] = await breaker.get_stats()
            return stats

    async def reset_all_stats(self):
        """Reset statistics for all circuit breakers."""
        async with self._lock:
            for breaker in self._breakers.values():
                await breaker.reset_stats()

    def list_breakers(self) -> list:
        """List all circuit breaker names."""
        return list(self._breakers.keys())


# Global instance
global_circuit_breaker_manager = GlobalCircuitBreakerManager()


# Convenience functions
async def create_circuit_breaker(
    name: str,
    failure_threshold: int = 5,
    recovery_timeout: float = 60.0,
    success_threshold: int = 3,
) -> CircuitBreaker:
    """Create a global circuit breaker."""
    return await global_circuit_breaker_manager.get_breaker(
        name, failure_threshold, recovery_timeout, success_threshold
    )


async def circuit_breaker_call(name: str, func: Callable[..., T], *args, **kwargs) -> T:
    """Execute function with global circuit breaker."""
    return await global_circuit_breaker_manager.call(name, func, *args, **kwargs)

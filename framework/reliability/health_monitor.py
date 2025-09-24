"""
Health monitoring utilities for system health tracking.

This module provides health monitoring capabilities to track system
performance and detect degradation.
"""

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Protocol

logger = logging.getLogger(__name__)


class HealthStatus(Enum):
    """Health status levels."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"
    UNKNOWN = "unknown"


@dataclass
class HealthThresholds:
    """Health monitoring thresholds."""

    error_rate_warning: float = 0.05  # 5%
    error_rate_critical: float = 0.10  # 10%
    response_time_warning: float = 5.0  # 5 seconds
    response_time_critical: float = 10.0  # 10 seconds


class HealthCheckResult:
    """Result of a health check."""

    def __init__(
        self,
        status: HealthStatus,
        message: str = "",
        details: dict[str, Any] | None = None,
        timestamp: datetime | None = None,
    ):
        self.status = status
        self.message = message
        self.details = details or {}
        self.timestamp = timestamp or datetime.utcnow()

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary."""
        return {
            "status": self.status.value,
            "message": self.message,
            "details": self.details,
            "timestamp": self.timestamp.isoformat(),
        }


class HealthMetrics:
    """System health metrics collector."""

    def __init__(
        self,
        window_size: int = 100,
        thresholds: HealthThresholds | None = None,
        name: str | None = None,
    ):
        """
        Initialize health metrics collector.

        Args:
            window_size: Size of sliding window for metrics
            thresholds: Health thresholds for status determination
            name: Optional name for the metrics collector
        """
        self.window_size = window_size
        self.thresholds = thresholds or HealthThresholds()
        self.name = name or "SystemHealth"

        # Metrics storage
        self.request_times = deque(maxlen=window_size)
        self.request_statuses = deque(maxlen=window_size)

        # Counters
        self.total_requests = 0
        self.total_errors = 0
        self.total_duration = 0.0

        # Lifecycle
        self.start_time = time.time()
        self._lock = asyncio.Lock()

        logger.info(
            f"{self.name} health metrics initialized with window size {window_size}"
        )

    async def record_request(
        self,
        duration: float,
        success: bool,
        error_type: str | None = None,
        metadata: dict[str, Any] | None = None,
    ):
        """Record a request's metrics."""
        async with self._lock:
            self.request_times.append(duration)
            self.request_statuses.append(
                {
                    "success": success,
                    "error_type": error_type,
                    "metadata": metadata or {},
                    "timestamp": time.time(),
                }
            )

            self.total_requests += 1
            self.total_duration += duration

            if not success:
                self.total_errors += 1

            logger.debug(
                f"{self.name} recorded request: {duration:.3f}s, success={success}"
            )

    async def get_health_stats(self) -> dict[str, Any]:
        """Get current health statistics."""
        async with self._lock:
            if not self.request_times:
                return {
                    "status": HealthStatus.UNKNOWN.value,
                    "total_requests": 0,
                    "error_rate": 0.0,
                    "avg_response_time": 0.0,
                    "uptime_seconds": time.time() - self.start_time,
                    "window_size": self.window_size,
                    "thresholds": {
                        "error_rate_warning": self.thresholds.error_rate_warning,
                        "error_rate_critical": self.thresholds.error_rate_critical,
                        "response_time_warning": self.thresholds.response_time_warning,
                        "response_time_critical": self.thresholds.response_time_critical,
                    },
                }

            # Calculate recent metrics (from sliding window)
            recent_error_count = sum(
                1 for status in self.request_statuses if not status["success"]
            )
            recent_error_rate = (
                recent_error_count / len(self.request_statuses)
                if self.request_statuses
                else 0.0
            )
            avg_response_time = sum(self.request_times) / len(self.request_times)

            # Calculate overall metrics
            overall_error_rate = (
                self.total_errors / self.total_requests
                if self.total_requests > 0
                else 0.0
            )
            overall_avg_response_time = (
                self.total_duration / self.total_requests
                if self.total_requests > 0
                else 0.0
            )

            # Determine health status
            status = self._determine_health_status(recent_error_rate, avg_response_time)

            return {
                "status": status.value,
                "total_requests": self.total_requests,
                "total_errors": self.total_errors,
                "recent_requests": len(self.request_times),
                "recent_errors": recent_error_count,
                "recent_error_rate": recent_error_rate,
                "overall_error_rate": overall_error_rate,
                "avg_response_time": avg_response_time,
                "overall_avg_response_time": overall_avg_response_time,
                "max_response_time": (
                    max(self.request_times) if self.request_times else 0.0
                ),
                "min_response_time": (
                    min(self.request_times) if self.request_times else 0.0
                ),
                "uptime_seconds": time.time() - self.start_time,
                "window_size": self.window_size,
                "thresholds": {
                    "error_rate_warning": self.thresholds.error_rate_warning,
                    "error_rate_critical": self.thresholds.error_rate_critical,
                    "response_time_warning": self.thresholds.response_time_warning,
                    "response_time_critical": self.thresholds.response_time_critical,
                },
            }

    def _determine_health_status(
        self, error_rate: float, avg_response_time: float
    ) -> HealthStatus:
        """Determine health status based on metrics."""
        # Check critical conditions first
        if (
            error_rate > self.thresholds.error_rate_critical
            or avg_response_time > self.thresholds.response_time_critical
        ):
            return HealthStatus.UNHEALTHY

        # Check warning conditions
        if (
            error_rate > self.thresholds.error_rate_warning
            or avg_response_time > self.thresholds.response_time_warning
        ):
            return HealthStatus.DEGRADED

        # All good
        return HealthStatus.HEALTHY

    async def reset_metrics(self):
        """Reset all metrics."""
        async with self._lock:
            self.request_times.clear()
            self.request_statuses.clear()
            self.total_requests = 0
            self.total_errors = 0
            self.total_duration = 0.0
            self.start_time = time.time()

            logger.info(f"{self.name} metrics reset")

    async def get_error_breakdown(self) -> dict[str, Any]:
        """Get breakdown of errors by type."""
        async with self._lock:
            error_types = {}

            for status in self.request_statuses:
                if not status["success"] and status["error_type"]:
                    error_type = status["error_type"]
                    error_types[error_type] = error_types.get(error_type, 0) + 1

            return {
                "total_errors": len(
                    [s for s in self.request_statuses if not s["success"]]
                ),
                "error_types": error_types,
                "most_common_error": (
                    max(error_types.items(), key=lambda x: x[1])[0]
                    if error_types
                    else None
                ),
            }


# Health check protocol
class HealthCheckProvider(Protocol):
    """Protocol for health check providers."""

    async def health_check(self) -> HealthCheckResult:
        """Perform health check."""
        ...


class SystemHealthMonitor:
    """System-wide health monitor."""

    def __init__(self):
        self.providers: dict[str, HealthCheckProvider] = {}
        self.metrics = HealthMetrics(name="SystemHealthMonitor")
        self._lock = asyncio.Lock()

    async def register_provider(self, name: str, provider: HealthCheckProvider):
        """Register a health check provider."""
        async with self._lock:
            self.providers[name] = provider
            logger.info(f"Registered health check provider: {name}")

    async def unregister_provider(self, name: str):
        """Unregister a health check provider."""
        async with self._lock:
            if name in self.providers:
                del self.providers[name]
                logger.info(f"Unregistered health check provider: {name}")

    async def check_health(self, provider_name: str | None = None) -> dict[str, Any]:
        """Check health of specific provider or all providers."""
        if provider_name:
            if provider_name not in self.providers:
                raise ValueError(f"Health check provider '{provider_name}' not found")

            result = await self.providers[provider_name].health_check()
            return {provider_name: result.to_dict()}

        # Check all providers
        results = {}
        overall_status = HealthStatus.HEALTHY

        for name, provider in self.providers.items():
            try:
                result = await provider.health_check()
                results[name] = result.to_dict()

                # Determine overall status (worst status wins)
                if result.status == HealthStatus.UNHEALTHY:
                    overall_status = HealthStatus.UNHEALTHY
                elif (
                    result.status == HealthStatus.DEGRADED
                    and overall_status == HealthStatus.HEALTHY
                ):
                    overall_status = HealthStatus.DEGRADED

            except Exception as e:
                logger.error(f"Health check failed for provider '{name}': {e}")
                results[name] = {
                    "status": HealthStatus.UNHEALTHY.value,
                    "message": f"Health check failed: {str(e)}",
                    "details": {"error": str(e)},
                    "timestamp": datetime.utcnow().isoformat(),
                }
                overall_status = HealthStatus.UNHEALTHY

        # Add system metrics
        system_stats = await self.metrics.get_health_stats()

        return {
            "overall_status": overall_status.value,
            "providers": results,
            "system_metrics": system_stats,
            "timestamp": datetime.utcnow().isoformat(),
        }

    async def get_system_stats(self) -> dict[str, Any]:
        """Get system-wide health statistics."""
        return await self.metrics.get_health_stats()


# Global instance
global_health_monitor = SystemHealthMonitor()


# Convenience functions
async def register_health_check(name: str, provider: HealthCheckProvider):
    """Register a health check provider."""
    await global_health_monitor.register_provider(name, provider)


async def check_system_health() -> dict[str, Any]:
    """Check overall system health."""
    return await global_health_monitor.check_health()


async def get_system_health_stats() -> dict[str, Any]:
    """Get system health statistics."""
    return await global_health_monitor.get_system_stats()


async def record_system_request(
    duration: float, success: bool, error_type: str | None = None
):
    """Record a system request for health monitoring."""
    await global_health_monitor.metrics.record_request(duration, success, error_type)

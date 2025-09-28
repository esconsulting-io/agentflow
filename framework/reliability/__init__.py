"""
Reliability patterns for AgentFlow framework.

This module provides production-ready reliability patterns including:
- Rate limiting with token bucket algorithm
- Circuit breakers for handling service failures
- Health monitoring and system observability
"""

from framework.reliability.circuit_breaker import (
    CircuitBreaker,
    CircuitBreakerConfig,
    CircuitBreakerError,
    CircuitBreakerState,
    GlobalCircuitBreakerManager,
    circuit_breaker_call,
    create_circuit_breaker,
    global_circuit_breaker_manager,
)
from framework.reliability.health_monitor import (
    HealthCheckProvider,
    HealthCheckResult,
    HealthMetrics,
    HealthStatus,
    HealthThresholds,
    SystemHealthMonitor,
    check_system_health,
    get_system_health_stats,
    global_health_monitor,
    record_system_request,
    register_health_check,
)
from framework.reliability.rate_limiter import (
    GlobalRateLimiter,
    RateLimiter,
    RateLimiterConfig,
    create_rate_limiter,
    global_rate_limiter,
    rate_limit,
)

__all__ = [
    # Rate limiting
    "RateLimiter",
    "GlobalRateLimiter",
    "RateLimiterConfig",
    "global_rate_limiter",
    "create_rate_limiter",
    "rate_limit",
    # Circuit breaking
    "CircuitBreaker",
    "CircuitBreakerState",
    "CircuitBreakerConfig",
    "CircuitBreakerError",
    "GlobalCircuitBreakerManager",
    "global_circuit_breaker_manager",
    "create_circuit_breaker",
    "circuit_breaker_call",
    # Health monitoring
    "HealthMetrics",
    "HealthStatus",
    "HealthThresholds",
    "HealthCheckResult",
    "HealthCheckProvider",
    "SystemHealthMonitor",
    "global_health_monitor",
    "register_health_check",
    "check_system_health",
    "get_system_health_stats",
    "record_system_request",
]

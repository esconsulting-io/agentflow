"""Bounded Redis client for fail-closed budget admission."""

from typing import Any

from agentflow_core.utils.redis_pool import RedisClientLimits, build_redis_client


def create_budget_redis_client(
    redis_url: str,
    *,
    max_connections: int,
    pool_wait_seconds: float,
    socket_timeout_seconds: float,
) -> Any:
    """Create the fail-closed budget client with bounded connection pressure."""

    if not redis_url:
        raise ValueError("redis_url is required")
    if max_connections <= 0 or pool_wait_seconds <= 0 or socket_timeout_seconds <= 0:
        raise ValueError("Budget Redis pool and timeout settings must be positive")

    return build_redis_client(
        redis_url,
        RedisClientLimits(
            max_connections=max_connections,
            pool_timeout=pool_wait_seconds,
            socket_timeout=socket_timeout_seconds,
            socket_connect_timeout=socket_timeout_seconds,
            health_check_interval=0,
        ),
    )

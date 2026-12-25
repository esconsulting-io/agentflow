"""Typed, read-only host configuration for extensions, instead of importing ``config.settings``."""

from __future__ import annotations

from dataclasses import dataclass

from agentflow_core.config.settings import (
    AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED,
    DEFAULT_CONCURRENCY_LIMIT,
    settings,
)

__all__ = ["HostConfig", "host_config"]


@dataclass(frozen=True, slots=True)
class HostConfig:
    """Host values an extension may read. Add a field here (an additive API change) rather than reading settings."""

    environment: str
    """Deployment environment name (for example ``dev`` or ``prod``); use it to namespace cache and storage keys."""
    default_concurrency_limit: int
    """Default bound for parallel I/O (``asyncio.Semaphore``) inside one request."""
    declared_integration_gating_enabled: bool
    """Whether integrations are offered only when the installation declared them."""


def host_config() -> HostConfig:
    """The current host configuration."""
    return HostConfig(
        environment=settings.ENVIRONMENT,
        default_concurrency_limit=DEFAULT_CONCURRENCY_LIMIT,
        declared_integration_gating_enabled=AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED,
    )

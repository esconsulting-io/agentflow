"""Tenant service tier bound to the current request."""

from contextvars import ContextVar
from typing import Literal

ServiceTier = Literal["auto", "default", "flex", "priority"]
tenant_service_tier: ContextVar[ServiceTier | None] = ContextVar("tenant_service_tier", default=None)


def clear_tenant_service_tier() -> None:
    """Clear any tenant-scoped service tier from request context."""
    tenant_service_tier.set(None)

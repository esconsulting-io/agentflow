"""Installation-owned tenant discovery, independent of any storage vendor."""

from collections.abc import Mapping
import importlib
import re
from typing import Protocol, cast

from agentflow_core.config import environment as envvars

TENANT_DISCOVERY_PROVIDER_ENV = envvars.AGENTFLOW_TENANT_DISCOVERY_PROVIDER.name
_PROVIDER_PATH = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*", re.ASCII)


class TenantDiscoveryProvider(Protocol):
    """Read the complete active roster; raise on unavailable or invalid state.

    Called off the event loop by runtime discovery and directly by migration
    tooling. Implementations own bounded I/O, timeouts, caching and freshness.
    Reading a roster must never provision resources or grant user permissions.
    """

    def __call__(self, env: Mapping[str, str]) -> list[str]: ...


def discover_extension_tenants(env: Mapping[str, str]) -> list[str] | None:
    """Invoke the explicitly configured module:function without loading HTTP routes."""
    path = env.get(TENANT_DISCOVERY_PROVIDER_ENV, "")
    if not path:
        return None
    if not _PROVIDER_PATH.fullmatch(path):
        raise ValueError(f"{TENANT_DISCOVERY_PROVIDER_ENV} must be an exact module:function path")
    module_name, function_name = path.split(":")
    provider = cast(TenantDiscoveryProvider, getattr(importlib.import_module(module_name), function_name))
    if not callable(provider):
        raise ValueError("Tenant discovery provider must be callable")
    tenants = provider(env)
    if not isinstance(tenants, list) or any(not isinstance(tenant, str) for tenant in tenants):
        raise ValueError("Tenant discovery provider must return a list of exact tenant names")
    return tenants

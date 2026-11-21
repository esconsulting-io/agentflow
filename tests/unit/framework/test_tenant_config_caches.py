"""Tenant config caches stay bounded per worker."""

from __future__ import annotations

import pytest

from framework.services import tenant_config_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_the_tenant_scoped_caches_are_bounded() -> None:
    """Both caches are keyed by tenant, and one worker can serve any tenant.

    Unbounded, they retained one entry per tenant ever routed to the worker for
    the life of the process — a slow leak proportional to the customer list.
    """
    caches = (tenant_config_service._cache, tenant_config_service._service_tier_cache)
    for cache in caches:
        cache.clear()
    try:
        for index in range(tenant_config_service._CACHE_MAX_ENTRIES + 50):
            tenant_config_service._cache.set(f"tenant-{index}", None)
            tenant_config_service._service_tier_cache.set(f"tenant-{index}", None)

        for cache in caches:
            assert len(cache) == tenant_config_service._CACHE_MAX_ENTRIES
            assert "tenant-0" not in cache
            assert "tenant-1073" in cache
    finally:
        for cache in caches:
            cache.clear()

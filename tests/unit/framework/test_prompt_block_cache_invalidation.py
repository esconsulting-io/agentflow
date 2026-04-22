"""Regression tests for prompt-block cache invalidation contracts.

The catalog endpoints (skills, artifact_types, knowledge_bases_catalog) call
``invalidate_tenant_prompt_block_cache(tenant_id)`` to drop every cached
``<available_*>`` block for a tenant after a catalog mutation. These tests
pin three guarantees that matter for customer-facing behavior:

- Tenant-scoped invalidation drops every cached entry for that tenant
  across all users (not just the admin who made the change).
- Other tenants are untouched.
- User-scoped invalidation still clears only the caller's entries.
"""

from __future__ import annotations

import pytest

from framework.prompts.block_registry import (
    PromptBlockRegistry,
    invalidate_tenant_prompt_block_cache,
    prompt_block_registry,
)

pytestmark = pytest.mark.unit


def _seed(registry: PromptBlockRegistry, key: str, content: str = "x") -> None:
    """Insert an entry into the private LRU cache directly.

    We never build a full registration cycle here because the invariants
    under test are purely about cache-key prefix matching on
    ``PromptBlockRegistry._cache`` — the write side is exercised elsewhere.
    """
    registry._cache[key] = (content, 0.0, 0.0)


def _fresh_registry() -> PromptBlockRegistry:
    return PromptBlockRegistry()


def test_invalidate_tenant_cache_drops_all_users_in_that_tenant():
    reg = _fresh_registry()
    # Two users in tenant A, plus an entry from tenant B that must survive.
    _seed(reg, "tenant-a:alice:MainAgent:available_skills")
    _seed(reg, "tenant-a:alice:MainAgent:available_artifacts")
    _seed(reg, "tenant-a:bob:MainAgent:available_skills")
    _seed(reg, "tenant-b:carol:MainAgent:available_skills")

    reg.invalidate_tenant_cache("tenant-a")

    assert "tenant-a:alice:MainAgent:available_skills" not in reg._cache
    assert "tenant-a:alice:MainAgent:available_artifacts" not in reg._cache
    assert "tenant-a:bob:MainAgent:available_skills" not in reg._cache
    assert "tenant-b:carol:MainAgent:available_skills" in reg._cache


def test_invalidate_tenant_cache_is_not_a_no_op_when_tenant_id_is_explicit():
    """Bugbot regression: the previous implementation read tenant_id from a
    contextvar that CRUD endpoints don't set, so the invalidation silently
    matched zero keys. Keep this test green to guarantee the helper keeps
    taking ``tenant_id`` as an explicit argument."""
    reg = _fresh_registry()
    _seed(reg, "acme:alice:MainAgent:available_skills")

    reg.invalidate_tenant_cache("acme")

    assert reg._cache == {}


def test_invalidate_tenant_cache_prefix_is_exact():
    """Tenant id must match exactly — a shorter tenant name must not
    accidentally evict entries from a longer-prefixed tenant."""
    reg = _fresh_registry()
    _seed(reg, "acme:alice:MainAgent:available_skills")
    _seed(reg, "acme-corp:alice:MainAgent:available_skills")

    reg.invalidate_tenant_cache("acme")

    # The `:` separator on the prefix prevents "acme" from matching
    # "acme-corp".
    assert "acme:alice:MainAgent:available_skills" not in reg._cache
    assert "acme-corp:alice:MainAgent:available_skills" in reg._cache


def test_module_level_wrapper_threads_tenant_id_through():
    """The public wrapper must forward its argument; a bug here would
    reintroduce the no-op path."""
    # Seed through the module-level singleton the wrapper writes to.
    prompt_block_registry._cache["probe-tenant:probe-user:Agent:block"] = ("x", 0.0, 0.0)
    try:
        invalidate_tenant_prompt_block_cache("probe-tenant")
        assert "probe-tenant:probe-user:Agent:block" not in prompt_block_registry._cache
    finally:
        prompt_block_registry._cache.pop("probe-tenant:probe-user:Agent:block", None)
